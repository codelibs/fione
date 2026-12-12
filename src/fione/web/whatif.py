"""What if a row were different: one row of the model's training data as a form, predicted with
the values as they were and as typed."""

import math

import pandas as pd
from fastapi import APIRouter, Request
from fastapi.responses import Response

from fione.api.deps import Conn
from fione.models.service import ModelRecord
from fione.predict.batch import check_inputs, instances_frame
from fione.projects import service as projects
from fione.projects.ingest import read_dataset_rows
from fione.projects.service import DatasetNotFound
from fione.web.access import Ctx, action, model_in, page
from fione.web.automl import Posted, _text
from fione.web.easyml import Refused, refusals
from fione.web.views import UiError, render

router = APIRouter(include_in_schema=False)

PATH = "/projects/{pid}/models/{mid}/what-if"
PREFIX = "c."  # a column's field, apart from the form's own (a column may have any name)
MAX_COLUMNS = 200  # a form with more fields is not one to type into
MAX_CLASSES = 10  # probabilities shown, the largest first
_REFUSALS = {  # the explanations' refusals in this page's words
    "explain.failed": "whatif.failed",
    "explain.busy": "whatif.busy",
    "explain.too_large": "whatif.unavailable",
    "explain.untrusted": "whatif.unavailable",
    "explain.model_gone": "whatif.unavailable",
    "explain.broken": "whatif.unavailable",
}


def _missing(value) -> bool:
    return value is None or (pd.api.types.is_scalar(value) and bool(pd.isna(value)))


def _shown(value) -> str:
    return "" if _missing(value) else str(value)


def _typed(text: str, original, numeric: bool):
    """The value a field stands for; the row's own value while the field still shows it."""
    # a browser drops line breaks from the value of a text field
    shown = _shown(original).replace("\r", "").replace("\n", "")
    if original is not None and text.replace("\r", "").replace("\n", "") == shown:
        return original
    if numeric:
        if not text.strip():
            return math.nan
        number = float(text)
        if not math.isfinite(number):  # the model would read it as a gap without a word
            raise ValueError
        return number
    if not text:
        return None
    if pd.api.types.is_bool(original) and text.strip().lower() in ("true", "false"):
        return text.strip().lower() == "true"
    return text


def _base(model) -> list[str]:
    """The base column where it is not an input (a constant one is dropped): predicting needs it
    all the same."""
    base = model.config.base_column
    return [base] if base and base not in model.columns else []


def _starting_row(request: Request, conn, ctx: Ctx, record: ModelRecord, columns, number: int):
    """Row ``number`` (from 1) of the training data, or None when it is gone or lacks columns."""
    try:
        dataset = projects.get_dataset(conn, record.dataset_id)
    except DatasetNotFound:
        return None, 0
    if dataset.project_id != ctx.project.id or not set(columns) <= {n for n, _ in dataset.schema}:
        return None, 0
    number = min(max(number, 1), max(dataset.n_rows, 1))
    frame = read_dataset_rows(request.app.state.storage, dataset, number - 1, 1, list(columns))
    if not len(frame):
        return None, 0
    return {name: frame[name].iloc[0] for name in columns}, number


def _predicted(model, row: dict) -> dict:
    frame = instances_frame(model, [row], "row")
    for name in _base(model):
        frame[name] = [row.get(name)]
    check_inputs(model, frame)
    found = {"value": model.predict(frame).iloc[0], "classes": []}
    if model.classes_ is not None:
        shares = model.predict_proba(frame).iloc[0].sort_values(ascending=False)
        found["classes"] = [(str(k), float(v)) for k, v in shares.head(MAX_CLASSES).items()]
    return found


def _view(request: Request, conn, ctx: Ctx, record: ModelRecord, number: int, posted) -> Response:
    """The form; with ``posted`` values, the predictions too."""
    view = {"record": record, "row": 0, "fields": [], "before": None, "after": None}
    error, status = None, 200
    live = request.app.state.live_models
    try:
        with refusals():
            live.check(record)
            with live.use(record) as model:
                columns = list(model.columns)
                if len(columns) > MAX_COLUMNS:
                    raise Refused("whatif.too_wide")
                numeric = set(model.prep.numeric_columns)
                kept = _base(model)
                start, view["row"] = _starting_row(
                    request, conn, ctx, record, [*columns, *kept], number
                )
                texts = (
                    {c: _shown(start[c]) if start else "" for c in columns}
                    if posted is None
                    else {c: _text(posted, PREFIX + c) for c in columns}
                )
                view["fields"] = [(c, texts[c], c in numeric) for c in columns]
                if start:
                    view["before"] = _predicted(model, start)
                if posted is not None:
                    row, wrong = {c: start[c] for c in kept if start}, []
                    for c in columns:
                        try:
                            row[c] = _typed(texts[c], start[c] if start else None, c in numeric)
                        except ValueError:
                            wrong.append(c)
                    if wrong:
                        error, status = ("whatif.not_numbers", ", ".join(wrong)), 422
                    else:
                        view["after"] = _predicted(model, row)
    except Refused as e:
        error, status = (_REFUSALS.get(e.key, e.key), e.detail), 422
    return render(request, "whatif.html", ctx.auth, status=status, ctx=ctx, error=error, **view)


def _number(text: str) -> int:
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 12 else 1


@router.get(PATH)
def what_if(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    return _view(request, conn, ctx, record, _number(request.query_params.get("row", "")), None)


@router.post(PATH)
def what_if_predict(request: Request, conn: Conn, pid: str, mid: str, form: Posted) -> Response:
    ctx = action(request, conn, pid, _text(form, "csrf_token"), need="read")
    record = model_in(conn, ctx, mid)
    if form is None:
        raise UiError(400, "error.form")
    return _view(request, conn, ctx, record, _number(_text(form, "row")), form)
