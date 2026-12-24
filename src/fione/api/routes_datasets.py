"""Datasets of a project: upload, metadata, download, preview and profiles (EDA).

Every dataset id is checked against the project in the path: a dataset of another project
is a 404, whatever the caller may see elsewhere.
"""

import datetime
import math
from dataclasses import asdict, replace
from pathlib import Path
from typing import Annotated

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.responses import JSONResponse

from fione.api.deps import AuthDep, Conn, ProjectContext, project_access
from fione.api.downloads import attachment, content_disposition, tmp_dir
from fione.api.errors import ApiError, not_found, service_errors
from fione.api.schemas import IdPath, dataset_out
from fione.data.profile import SCORE_REASONS, forecast_leaks, leak_check, profile_dataset
from fione.engine.events import jsonable
from fione.jobs import images_handler, store
from fione.jobs.store import Job
from fione.projects import service
from fione.projects.ingest import (
    export_csv,
    ingest_csv,
    read_dataset_runs,
    read_dataset_sample,
    skipped_documents,
)
from fione.projects.service import Dataset, DatasetNotFound, DatasetType

router = APIRouter(prefix="/projects/{project_id}/datasets", tags=["datasets"])

MAX_PREVIEW_ROWS = 200
# Profiles describe a sample of the rows of a dataset spread over all of it, so a request costs
# bounded memory.
PROFILE_SAMPLE_ROWS = 100_000
# The profile is computed in the web process: fewer rows for wide data, so it costs about
# PROFILE_CELLS cells whatever the shape, but never under PROFILE_MIN_ROWS rows.
PROFILE_CELLS = 2_000_000
PROFILE_MIN_ROWS = 500
_MAX_NAME_LEN = 100

Reader = Annotated[ProjectContext, Depends(project_access("read"))]
Writer = Annotated[ProjectContext, Depends(project_access("write"))]

_UPLOAD_SCHEMA = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["name", "type", "file"],
                    "properties": {
                        "name": {"type": "string", "maxLength": _MAX_NAME_LEN},
                        "type": {"type": "string", "enum": [t.value for t in DatasetType]},
                        "file": {"type": "string", "format": "binary"},
                    },
                }
            }
        },
    }
}


def _dataset(conn, ctx: ProjectContext, dataset_id: int) -> Dataset:
    try:
        dataset = service.get_dataset(conn, dataset_id)
    except DatasetNotFound:
        raise not_found("dataset not found") from None
    if dataset.project_id != ctx.project.id:
        raise not_found("dataset not found")
    return dataset


@router.get("")
def list_datasets(ctx: Reader, conn: Conn) -> list[dict]:
    return [dataset_out(d) for d in service.list_datasets(conn, ctx.project.id)]


def _form_text(form, field: str) -> str:
    value = form.get(field)
    if not isinstance(value, str):
        raise ApiError(422, "invalid", f"{field}: a text field is required")
    return value.strip()


@router.post(
    "",
    status_code=201,
    openapi_extra=_UPLOAD_SCHEMA,
    responses={202: {"description": "A ZIP of images: the job that makes the dataset (job_id)"}},
)
async def upload_dataset(ctx: Writer, request: Request, conn: Conn):
    """Upload a CSV or another file ingest reads (multipart fields ``name``, ``type`` =
    train|test|predict, ``file``).

    The form is parsed only after authorization (no body parameters are declared, so FastAPI
    does not read the body first); the file is streamed through ingest, which converts it to
    Parquet. Over ``max_upload_bytes`` -> 413 with nothing stored.

    A ZIP of images is read by a job: the answer is 202 with ``{"job_id": ...}``, and the
    finished job's result has ``dataset_id``.
    """
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise ApiError(415, "unsupported_media_type", "Content-Type must be multipart/form-data")
    form = await request.form(max_files=1, max_fields=2)
    try:
        name = _form_text(form, "name")
        if not 1 <= len(name) <= _MAX_NAME_LEN:
            raise ApiError(422, "invalid", f"name must be 1-{_MAX_NAME_LEN} characters")
        type_ = _form_text(form, "type")
        if type_ not in {t.value for t in DatasetType}:
            raise ApiError(422, "invalid", "type must be train, test or predict")
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise ApiError(422, "invalid", "file: a file field is required")
        made = await ingest_upload(
            request,
            conn,
            ctx.project.id,
            name,
            DatasetType(type_),
            upload,
            images_owner=ctx.user.id,
        )
    finally:
        await form.close()
    if isinstance(made, Job):  # a ZIP of images: the job makes the dataset
        return JSONResponse({"job_id": made.id}, status_code=202)
    return await uploaded_out(request, made)


async def uploaded_out(request: Request, dataset: Dataset) -> dict:
    """The answer to an upload: the dataset and, for a ZIP of documents with files that were
    not read, ``skipped`` (their number by reason)."""
    out = dataset_out(dataset, schema=True)
    if skipped := await run_in_threadpool(skipped_documents, request.app.state.storage, dataset):
        out["skipped"] = skipped
    return out


async def ingest_upload(
    request: Request,
    conn,
    project_id: str,
    name: str,
    type_: DatasetType,
    upload: UploadFile,
    *,
    images_owner: int | None = None,
    after: dict | None = None,
) -> Dataset | Job:
    """Ingest an uploaded CSV in a worker thread: ``ApiError`` 413 past ``max_upload_bytes``,
    ``IngestError`` for a file that is not a readable CSV. A ZIP of images is queued for a job
    owned by ``images_owner`` (with ``after`` in its payload) and the job is returned; without
    an owner it is refused."""
    settings = request.app.state.settings
    storage = request.app.state.storage

    def queue(archive: Path) -> Job:
        return images_handler.queue(
            storage, conn, settings, project_id, images_owner, name, type_, archive, after or {}
        )

    def ingest() -> Dataset | Job:
        try:
            return ingest_csv(
                request.app.state.storage,
                conn,
                project_id,
                name,
                type_,
                upload.file,
                max_bytes=settings.max_upload_bytes,
                tmp_dir=tmp_dir(settings),
                on_images=None if images_owner is None else queue,
            )
        except ValueError as e:
            if str(e).startswith("too large"):  # ingest's size refusal
                unpacked = " once unpacked" if str(e).endswith("unpacked") else ""
                message = f"the file exceeds {settings.max_upload_bytes} bytes{unpacked}"
                raise ApiError(413, "too_large", message) from e
            raise

    return await run_in_threadpool(ingest)


@router.get("/{dataset_id}")
def get_dataset(dataset_id: IdPath, ctx: Reader, conn: Conn) -> dict:
    return dataset_out(_dataset(conn, ctx, dataset_id), schema=True)


@router.get("/{dataset_id}/download")
def download_dataset(dataset_id: IdPath, ctx: Reader, auth: AuthDep, conn: Conn, request: Request):
    """The dataset as UTF-8 CSV, streamed. With an API token the values are as kept; a browser
    session, which opens it in a spreadsheet, gets texts that would be formulas behind a ``'``."""
    dataset = _dataset(conn, ctx, dataset_id)
    return attachment(
        export_csv(request.app.state.storage, dataset, spreadsheet=auth.via == "cookie"),
        "text/csv; charset=utf-8",
        content_disposition(dataset.name),
    )


def cell(value):
    """A JSON value: missing values as null, dates and times as ISO 8601 strings."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


@router.get("/{dataset_id}/preview")
def preview_dataset(
    dataset_id: IdPath,
    ctx: Reader,
    conn: Conn,
    request: Request,
    rows: int = Query(50, ge=1, le=MAX_PREVIEW_ROWS),
) -> dict:
    """The first ``rows`` rows (at most 200) as ``{"columns": [...], "rows": [[...]]}``."""
    dataset = _dataset(conn, ctx, dataset_id)
    frame = read_dataset_sample(request.app.state.storage, dataset, max_rows=rows)
    return {
        "columns": list(frame.columns),
        "rows": [
            [cell(v) for v in row]
            for row in frame.astype(object).itertuples(index=False, name=None)
        ],
    }


@router.get("/{dataset_id}/profile")
def profile(
    dataset_id: IdPath,
    ctx: Reader,
    conn: Conn,
    request: Request,
    target: str | None = Query(None, max_length=1000),
) -> dict:
    """Profile (EDA) of a sample of rows from across the dataset, at most 100,000 and fewer for
    wide data (about 2 million cells, but at least 500 rows): kinds, statistics,
    histograms, correlations and, with ``target``, leak suspects and ``derived`` (the number
    column and the category columns the target may be computed from, or null), ``paired`` (the
    two columns that fix it together, or null) and ``products`` (the pairs of number columns whose
    product or ratio it nearly is). For the UI, so
    ``top_values`` (raw cell values) are included, unlike the LLM-facing tools. ``n_rows`` is the
    whole dataset's row count, ``sample_rows`` the number profiled. Each leak suspect's ``kind`` is
    ``exact`` (the column is left out of the EasyML defaults) or ``score`` (a warning only: a
    strong legitimate column can score as high). Of a ``forecast_rows`` table only its ``known``
    columns are ``exact`` suspects. The leak check, which can take seconds, is kept
    per dataset and target in the app's leak-check cache (the UI's), unless its time budget
    ran out. Its entries have keys of their own: this sample is not the one the UI checks."""
    dataset = _dataset(conn, ctx, dataset_id)
    rows = max(PROFILE_MIN_ROWS, PROFILE_CELLS // max(1, dataset.n_cols))
    frame = read_dataset_runs(request.app.state.storage, dataset, min(rows, PROFILE_SAMPLE_ROWS))
    with service_errors():
        result = profile_dataset(frame)
        if target is not None:
            if target not in frame.columns:
                raise ValueError(f"target column '{target}' not found")
            check = request.app.state.ui_leaks.get(
                ("api-profile", dataset.id, target),
                lambda: leak_check(frame, result.columns, target),
                keep=lambda found: (
                    not (
                        found.partial or found.derived_cut or found.paired_cut or found.products_cut
                    )
                ),
            )
            result = replace(
                result,
                leak_suspects=forecast_leaks(
                    check.suspects, store.forecast_known(conn, dataset.id, target)
                ),
                leak_partial=check.partial,
                derived=check.derived,
                derived_cut=check.derived_cut,
                paired=check.paired,
                paired_cut=check.paired_cut,
                products=check.products,
                products_cut=check.products_cut,
            )
    out = {**asdict(result), "n_rows": dataset.n_rows, "sample_rows": len(frame)}
    out["leak_suspects"] = [
        {**s, "kind": "score" if s["reason"] in SCORE_REASONS else "exact"}
        for s in out["leak_suspects"]
    ]
    return jsonable(out)


@router.get("/{dataset_id}/columns/{column:path}")
def column_profile(
    dataset_id: IdPath, column: str, ctx: Reader, conn: Conn, request: Request
) -> dict:
    """One column's profile with its histogram, from a sample of up to 100,000 rows."""
    dataset = _dataset(conn, ctx, dataset_id)
    if column not in {name for name, _ in dataset.schema}:
        raise not_found("column not found")
    frame = read_dataset_runs(
        request.app.state.storage, dataset, PROFILE_SAMPLE_ROWS, columns=[column]
    )
    return jsonable(asdict(profile_dataset(frame).columns[0]))


@router.delete("/{dataset_id}", status_code=204)
def delete_dataset(dataset_id: IdPath, ctx: Writer, conn: Conn, request: Request) -> None:
    dataset = _dataset(conn, ctx, dataset_id)
    service.delete_dataset(conn, request.app.state.storage, dataset.id)
