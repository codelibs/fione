"""The ``batch_predict`` job: run a dataset through a model into a new ``predict`` dataset."""

import logging
import time
from collections.abc import Iterator

import numpy as np
import pandas as pd

from fione.config import load_secret
from fione.engine import explain
from fione.engine.artifact import IncompatibleModelError, UntrustedArtifactError
from fione.engine.config import ConfigError
from fione.engine.events import Event
from fione.engine.model import TrainedModel
from fione.jobs import store
from fione.jobs.handlers import JobContext, JobUserError, register_handler
from fione.models import service as models_service
from fione.predict import batch, shift
from fione.predict.batch import CHUNK_ROWS, PredictInputError, included_columns, predict_chunks
from fione.predict.scoring import labelled_scores
from fione.projects import ingest
from fione.projects import service as projects
from fione.projects.service import Dataset, DatasetType

log = logging.getLogger(__name__)

# Raised for what the user can fix; JobAbort and everything else keep their own handling.
USER_ERRORS = (PredictInputError, ConfigError, ingest.IngestError)


class _Cancelled(Exception):
    """Internal: the job was cancelled while the predictions were being written."""


def _keeping(chunks: Iterator[pd.DataFrame], columns: list[str], kept: list) -> Iterator:
    """The chunks, each one's ``columns`` added to ``kept`` on the way."""
    for chunk in chunks:
        kept.append(chunk[columns])
        yield chunk


def _learned_from(conn, record) -> set[int]:
    """The datasets the model of ``record`` learned from (the extra ones of a model that does
    not record them only while its training job is kept)."""
    learned = {record.dataset_id, *record.extra_dataset_ids}
    if record.job_id is not None:
        try:
            payload = store.get_job(conn, record.job_id).payload
        except KeyError:
            payload = {}
        learned.update(payload.get("extra_dataset_ids") or [])
    return learned


def _watched(ctx: JobContext, chunks: Iterator[pd.DataFrame], total: int) -> Iterator[pd.DataFrame]:
    """The chunks, with a stop check before each and a progress event after each.

    The last check is read forced, right before the caller stores the result, so a cancel is
    seen up to there and only one landing during the store itself needs the later undo.
    """
    done = 0
    while True:
        if ctx.should_stop():
            raise _Cancelled
        chunk = next(chunks, None)
        if chunk is None:
            break
        yield chunk
        done += len(chunk)
        message = f"predicted {done} of {total} rows"
        ctx.emit(Event("notice", data={"message": message, "rows_done": done, "rows_total": total}))
    if ctx.should_stop(force=True):
        raise _Cancelled


def _shift_notice(
    ctx: JobContext,
    model: TrainedModel,
    training_id: int | None,
    dataset: Dataset,
    frame: pd.DataFrame,
    named: set,
) -> dict | None:
    """The notice for rows (``frame``, read from ``dataset``) that can be told from the model's
    training rows, or None. Columns another notice has ``named`` are left out. Not judged without
    the training dataset or with few rows; a failure is logged and never stops the prediction."""
    if training_id is None or len(frame) < shift.SHIFT_MIN_BATCH_ROWS:
        return None
    try:
        training = projects.get_dataset(ctx.conn, training_id)
        both = {n for n, _ in training.schema} & set(frame.columns)
        numeric = set(model.prep.ranges)  # without the time and what moves with it
        inputs = [*model.prep.ranges, *model.prep.categories]
        columns = [n for n in inputs if n in both and n not in named]
        if training.project_id != dataset.project_id or not columns:
            return None
        columns, rows = shift.sample_of(columns)
        group = model.config.cv_group_column
        keyed = group is not None and group not in columns
        read = [*columns, group] if keyed and group in {n for n, _ in training.schema} else columns
        # single rows spread over the file, like the sample below: runs of neighbours would set a
        # sorted file apart from its own rows. Memory stays at one batch and the sample.
        train = ingest.read_dataset_runs(ctx.storage, training, rows, read, run=1)
        picked = np.random.default_rng(0).choice(len(frame), min(rows, len(frame)), replace=False)
        kept = [*columns, group] if keyed and group in frame.columns else columns
        test = frame.iloc[np.sort(picked)][kept].reset_index(drop=True)
        found = shift.separation(train, test, columns, numeric=numeric, group=group)
    except projects.DatasetNotFound:
        return None
    except Exception:
        log.exception("the shift check of job %s failed", ctx.job.id)
        return None
    if found is None or found[0] < shift.SHIFT_AUC or not found[1]:
        return None
    return batch.shift_notice(*found)


@register_handler("batch_predict")
def batch_predict(ctx: JobContext) -> None:
    """Predict, store the result as a ``predict`` dataset and record it.

    ``include_contributions`` (absent in older payloads: off) adds each row's contributions;
    the row cap is checked again here, before reading, since the payload may predate it.

    A cancelled run leaves no dataset row and no objects: the stop flag is read forced right
    before the result is stored and again after the row is inserted, the second time undoing
    the row and the object. A SIGKILL during the store can leave an unreferenced object under
    the project prefix; ``delete_project`` removes it.
    """
    payload = ctx.job.payload
    project_id = ctx.job.project_id
    try:
        record = models_service.get_model(ctx.conn, payload["model_id"])
        if record.project_id != project_id:
            raise models_service.ModelNotFound(record.id)
    except models_service.ModelNotFound as e:
        raise JobUserError("the model no longer exists") from e
    try:
        dataset = projects.get_dataset(ctx.conn, payload["dataset_id"])
        if dataset.project_id != project_id:
            raise projects.DatasetNotFound(dataset.id)
    except projects.DatasetNotFound as e:
        raise JobUserError("the dataset no longer exists") from e
    contributions = bool(payload.get("include_contributions"))
    if contributions:
        try:
            batch.check_contribution_rows(dataset.n_rows)
        except PredictInputError as e:
            raise JobUserError(str(e)) from e
    start = time.monotonic()
    try:
        model = models_service.load_trained(ctx.storage, record, load_secret(ctx.settings))
    except IncompatibleModelError as e:
        raise JobUserError(str(e)) from e
    except UntrustedArtifactError as e:
        raise JobUserError("the model file failed verification") from e
    if contributions:  # as the explain job: never more threads than its small calls need
        explain.cap_threads(model)
    try:
        frame = ingest.read_dataset(ctx.storage, dataset, nullable_dtypes=True)
        include = payload.get("include_columns")
        chunks = predict_chunks(
            model, frame, include, chunk_rows=CHUNK_ROWS, contributions=contributions
        )
        # kept when the data holds the answers; scores on rows the model learned from would
        # say nothing about new data
        predicted: list[pd.DataFrame] = []
        answered = model.target in frame.columns
        learned = answered and dataset.id in _learned_from(ctx.conn, record)
        if answered and not learned:
            chunks = _keeping(chunks, batch.prediction_columns(model), predicted)
        # A column that is empty in the first chunk still needs the type its source has.
        source = ingest.read_schema(ctx.storage, dataset)
        kept = included_columns(model, list(frame.columns), include, contributions=contributions)
        fallback = {out: source.field(column).type for out, column in kept.items()}
        ctx.emit(
            Event(
                "started",
                data={"model_id": record.id, "dataset_id": dataset.id, "n_rows": len(frame)},
            )
        )
        named = set()
        for check in (batch.emptier_notice, batch.outside_notice, batch.unseen_notice):
            notice = check(model, frame)
            if notice is not None:
                ctx.emit(Event("notice", data=notice))
                named.update(c["column"] for c in notice["columns"])
        notice = _shift_notice(ctx, model, record.dataset_id, dataset, frame, named)
        if notice is not None:
            ctx.emit(Event("notice", data=notice))
        created = ingest.ingest_batches(
            ctx.storage,
            ctx.conn,
            project_id,
            payload.get("name") or f"predict_{dataset.name}",
            DatasetType.PREDICT,
            _watched(ctx, chunks, len(frame)),
            fallback_types=fallback,
            source={"kind": "batch_predict", "model_id": record.id, "dataset_ids": [dataset.id]},
        )
    except _Cancelled:  # nothing was stored: the worker records the job as CANCELLED
        return
    except USER_ERRORS as e:
        raise JobUserError(str(e)) from e
    try:
        if ctx.should_stop(force=True):  # cancelled while storing: take the dataset back out
            projects.delete_dataset(ctx.conn, ctx.storage, created.id)
            return
        result = {
            "dataset_id": created.id,
            "n_rows": created.n_rows,
            "elapsed": time.monotonic() - start,
        }
        if learned and model.config.event_column is None:
            result["scores_withheld"] = True
        if predicted:
            answers = pd.concat(predicted, ignore_index=True)
            weight = model.config.weight_column
            scores = labelled_scores(
                model,
                frame[model.target],
                answers,
                frame[weight] if weight in frame.columns else None,
            )
            if scores is not None:
                result["scores"] = scores
        ctx.set_result(result)
        ctx.emit(Event("finished", data={"dataset_id": created.id, "n_rows": created.n_rows}))
    except BaseException:
        try:
            projects.delete_dataset(ctx.conn, ctx.storage, created.id)
        except Exception:
            # Never mask the original error (a JobAbort must stay a JobAbort).
            log.exception("could not remove dataset %s", created.id)
        raise
