"""The ``database_import`` job: the result of a query on a configured database as a dataset."""

import tempfile
from pathlib import Path

from fione.api.downloads import tmp_dir
from fione.engine.events import Event
from fione.jobs.handlers import JobContext, JobUserError, register_handler
from fione.projects import databases
from fione.projects import service as projects
from fione.projects.ingest import IngestError, ingest_csv
from fione.projects.service import DatasetType


@register_handler(databases.JOB_KIND)
def database_import(ctx: JobContext) -> None:
    """A cancelled run leaves no dataset: the stop flag is read between batches, forced right
    before the dataset is stored, and again once it is, which then deletes it."""
    payload, project_id = ctx.job.payload, ctx.job.project_id
    max_bytes = ctx.settings.max_upload_bytes
    too_large = f"the result is over {max_bytes} bytes; select fewer rows or columns"
    with tempfile.TemporaryDirectory(dir=tmp_dir(ctx.settings)) as work:
        result = Path(work) / "query.parquet"
        try:
            name = payload["connection"]
            connection = databases.find(ctx.conn, ctx.settings, name, project_id)
            complete = databases.write_result(
                name,
                connection,
                payload["query"],
                result,
                max_bytes=max_bytes,
                should_stop=ctx.should_stop,
            )
            if not complete or ctx.should_stop(force=True):
                return
            with result.open("rb") as f:  # ingested as an uploaded Parquet file
                dataset = ingest_csv(
                    ctx.storage,
                    ctx.conn,
                    project_id,
                    payload["name"],
                    DatasetType(payload["type"]),
                    f,
                    max_bytes=max_bytes,
                    tmp_dir=Path(work),
                    source={"kind": "database", "connection": name},
                )
        except (databases.ImportRefused, databases.QueryError) as e:
            raise JobUserError(str(e)) from None
        except IngestError as e:
            message = "the query returned no rows" if str(e) == "no data rows" else str(e)
            raise JobUserError(message) from None
        except ValueError as e:
            if not str(e).startswith("too large"):  # ingest's size refusal
                raise
            raise JobUserError(too_large) from None
    try:
        if ctx.should_stop(force=True):
            projects.delete_dataset(ctx.conn, ctx.storage, dataset.id)
            return
        ctx.set_result({"dataset_id": dataset.id, "n_rows": dataset.n_rows})
        ctx.emit(Event("finished", data={"dataset_id": dataset.id}))
    except BaseException:  # nothing is kept of a run that cannot be recorded
        projects.delete_dataset(ctx.conn, ctx.storage, dataset.id)
        raise
