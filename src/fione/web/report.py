"""A model report: one HTML file, with its style inside, to keep or hand on."""

import time

from fastapi import APIRouter, Request
from fastapi.responses import Response

from fione.api.deps import Conn
from fione.api.schemas import event_out
from fione.engine import metrics as engine_metrics
from fione.engine.artifact import UntrustedArtifactError, read_manifest
from fione.jobs import store
from fione.models.service import ModelRecord
from fione.projects import service as projects
from fione.projects.service import DatasetNotFound
from fione.web.access import model_in, page
from fione.web.models_ui import IMPORTANCE_ROWS, _config, _leaderboard, _number, _share
from fione.web.views import render

router = APIRouter(include_in_schema=False)

WARNINGS = 200


def _events(conn, record: ModelRecord) -> list | None:
    """The notices of the training job, or None when there is no job to read."""
    if record.job_id is None:
        return None
    try:
        store.get_job(conn, record.job_id)
    except KeyError:
        return None
    events = store.events_since(conn, record.job_id)
    return [event_out(i, e, admin=False)["data"] for i, e in events if e.type == "notice"]


def _columns(record: ModelRecord, dataset, inputs: list[str], notices: list) -> list[tuple]:
    """``(column, use key, detail)`` of every column of the training data; without the data,
    of what the model and its settings name."""
    config = record.config if isinstance(record.config, dict) else {}
    left_out = config.get("ignored_columns") or []
    constant = {
        column
        for notice in notices
        if notice.get("kind") == "columns_left_out"
        for column in notice.get("columns", [])
    }
    roles: dict[str, str] = {}
    for key, value in config.items():
        if key.endswith("_column") and isinstance(value, str):
            roles.setdefault(value, key)
    names = (
        [name for name, _ in dataset.schema]
        if dataset is not None
        else list(dict.fromkeys([*inputs, record.target, *roles, *left_out]))
    )
    found = []
    for name in names:
        if name == record.target:
            use = "target"
        elif name in inputs:
            use = "input"
        elif name in left_out:
            use = "excluded"
        elif name in constant:
            use = "constant"
        else:
            use = "role" if name in roles else "unused"
        found.append((name, f"report.use.{use}", roles.get(name)))
    return found


@router.get("/projects/{pid}/models/{mid}/report")
def report(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    try:
        manifest = read_manifest(request.app.state.storage, record.storage_prefix)
        inputs = manifest.columns
    except UntrustedArtifactError:
        inputs = []
    dataset = None
    if record.dataset_id is not None:
        try:
            dataset = projects.get_dataset(conn, record.dataset_id)
        except DatasetNotFound:
            pass
    notices = _events(conn, record)
    importance = record.importance if isinstance(record.importance, dict) else {}
    metrics = record.metrics if isinstance(record.metrics, dict) else {}
    response = render(
        request,
        "report.html",
        ctx.auth,
        ctx=ctx,
        record=record,
        created=record.created_at,
        made=time.time(),
        dataset=dataset,
        columns=_columns(record, dataset, inputs, notices or []),
        config=_config(record),
        metric_rows=[
            (str(name), _number(value))
            for name, value in metrics.items()
            if not str(name).startswith("auc_class[")
        ],
        known_metrics=engine_metrics.REGISTRY,
        leaderboard=_leaderboard(record),
        importance=sorted(
            ((str(k), _share(v)) for k, v in importance.items()), key=lambda kv: (-kv[1], kv[0])
        )[:IMPORTANCE_ROWS],
        warnings=None
        if notices is None
        else list(dict.fromkeys(str(n["message"]) for n in notices if n.get("message")))[:WARNINGS],
    )
    response.headers["Content-Disposition"] = (
        f'attachment; filename="model_{record.id}_report.html"'
    )
    return response
