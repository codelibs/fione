"""The ``images`` job: an uploaded ZIP of images read into a dataset (``projects/images.py``).

The upload stores the ZIP under the project and queues the job; the dataset is made when the
job ends, and the ZIP is removed.
"""

import importlib.util
import json
import logging
import shutil
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

import pyarrow.parquet as pq

from fione.config import Settings
from fione.engine.events import Event
from fione.jobs import store
from fione.jobs.handlers import JobContext, JobUserError, register_handler
from fione.projects import documents, images, ingest
from fione.projects import service as projects
from fione.projects.service import DatasetType
from fione.storage import Storage

log = logging.getLogger(__name__)

PROGRESS_SECS = 2.0  # between the progress events of one job


def queue(
    storage: Storage,
    conn: sqlite3.Connection,
    settings: Settings,
    project_id: str,
    owner_id: int,
    name: str,
    type: DatasetType,
    archive: Path,
    after: dict,
) -> store.Job:
    """Store the ZIP of images at ``archive`` and queue the job that reads it. ``after`` is kept
    in the payload (where the screen goes once the job is done)."""
    model = settings.image_model_path
    if model is None or not model.is_file() or importlib.util.find_spec("onnxruntime") is None:
        raise ingest.IngestError(
            "image files are not read here: the image model is not installed "
            "(FIONE_IMAGE_MODEL_PATH)"
        )
    key = f"projects/{project_id}/uploads/{uuid.uuid4().hex}.zip"
    with archive.open("rb") as f:
        storage.put(key, f)
    try:
        payload = {"key": key, "name": name, "type": type.value, **after}
        return store.enqueue(conn, "images", project_id, owner_id, payload)
    except BaseException:
        storage.delete(key)
        raise


def _remove_left_over(ctx: JobContext) -> None:
    """The ZIPs of this project's jobs that ended without running (or were killed)."""
    rows = ctx.conn.execute(
        "SELECT json_extract(payload_json, '$.key') FROM jobs WHERE kind = 'images'"
        " AND project_id = ? AND status IN ('failed', 'cancelled')",
        (ctx.job.project_id,),
    ).fetchall()
    for (key,) in rows:
        try:
            ctx.storage.delete(key)
        except Exception:
            log.exception("could not remove %s", key)


@register_handler("images")
def read_images(ctx: JobContext) -> None:
    """Read the ZIP and record it as a dataset; a cancelled run leaves neither."""
    payload = ctx.job.payload
    _remove_left_over(ctx)
    last = -PROGRESS_SECS

    def progress(done: int, total: int) -> None:
        nonlocal last
        if done < total and time.monotonic() - last < PROGRESS_SECS:
            return
        last = time.monotonic()
        message = f"read {done} of {total} files"
        data = {"message": message, "images_done": done, "images_total": total}
        ctx.emit(Event("notice", data=data))

    try:
        with tempfile.TemporaryDirectory(prefix="fione-images-") as work:
            archive, parquet = Path(work) / "upload.zip", Path(work) / "data.parquet"
            with ctx.storage.open_read(payload["key"]) as source, archive.open("wb") as f:
                shutil.copyfileobj(source, f)
            try:
                rows = images.convert(
                    archive,
                    parquet,
                    ctx.settings.image_model_path or Path(),
                    ctx.settings.max_upload_bytes,
                    progress=progress,
                    should_stop=ctx.should_stop,
                )
            except documents.TooLarge:
                limit = ctx.settings.max_upload_bytes
                raise JobUserError(f"the file exceeds {limit} bytes once unpacked") from None
            except (documents.DocumentsError, images.ModelError) as e:
                raise JobUserError(str(e)) from None
            if rows is None or ctx.should_stop(force=True):
                return
            dataset = ingest.register_table(
                ctx.storage,
                ctx.conn,
                ctx.job.project_id,
                payload["name"],
                DatasetType(payload["type"]),
                parquet,
            )
            skipped = (pq.read_metadata(parquet).metadata or {}).get(documents._SKIPPED_KEY)
        try:
            if ctx.should_stop(force=True):  # cancelled while storing: take the dataset back out
                projects.delete_dataset(ctx.conn, ctx.storage, dataset.id)
                return
            result = {"dataset_id": dataset.id, "n_rows": dataset.n_rows}
            if skipped:
                result["skipped"] = json.loads(skipped)
            ctx.set_result(result)
            ctx.emit(Event("finished", data=result))
        except BaseException:
            try:
                projects.delete_dataset(ctx.conn, ctx.storage, dataset.id)
            except Exception:
                # Never mask the original error (a JobAbort must stay a JobAbort).
                log.exception("could not remove dataset %s", dataset.id)
            raise
    finally:
        ctx.storage.delete(payload["key"])
