"""A search for the inputs that make a model's prediction high, low or close to a value, as a
page: the search, limits and checks are those of ``fione.predict.search_inputs``."""

import math

from fastapi import APIRouter, Request
from fastapi.responses import Response

from fione.api.deps import Conn
from fione.history import computes_only
from fione.models.service import ModelRecord
from fione.predict.search_inputs import GOALS, MAX_CHOICES, read_base_row, search_inputs
from fione.projects import service as projects
from fione.projects.service import Dataset, DatasetNotFound
from fione.web.access import Ctx, action, model_in, page
from fione.web.automl import Posted, _text
from fione.web.easyml import Refused, refusals
from fione.web.views import UiError, render
from fione.web.whatif import _REFUSALS, MAX_COLUMNS

router = APIRouter(include_in_schema=False)

PATH = "/projects/{pid}/models/{mid}/input-search"
_WORDS = {key: word.replace("whatif.", "input_search.") for key, word in _REFUSALS.items()}
# a column's fields by position in the model's columns, which may have any name
_FIELDS = ("use", "min", "max", "int", "choices", "fixed")


def _number(text: str) -> int | float:
    """A finite number; a whole one stays whole. ``ValueError`` otherwise."""
    number = float(text)
    if not math.isfinite(number):
        raise ValueError
    try:
        return int(text)
    except ValueError:
        return number


def _training_data(conn, ctx: Ctx, record: ModelRecord) -> Dataset | None:
    if record.dataset_id is None:
        return None
    try:
        dataset = projects.get_dataset(conn, record.dataset_id)
    except DatasetNotFound:
        return None
    return dataset if dataset.project_id == ctx.project.id else None


def _blank(model, index: int, column: str, whole: set[str]) -> dict:
    """A column's form before anything is typed: the training range and values. ``whole`` names
    the columns of whole numbers."""
    low, high = model.prep.ranges.get(column, ("", ""))
    learned = model.prep.categories.get(column, model.prep.frequencies.get(column))
    choices = "\n".join(map(str, learned)) if learned and len(learned) <= MAX_CHOICES else ""
    numeric = column in model.prep.numeric_columns
    integer = numeric and column in whole and column in model.prep.ranges
    if integer:
        low, high = int(low), int(high)
    values = ("hold", str(low), str(high), "1" if integer else "", "" if numeric else choices, "")
    return {"name": column, "index": index, "numeric": numeric} | dict(
        zip(_FIELDS, values, strict=True)
    )


def _request(fields: list[dict], posted) -> tuple[dict, dict, list[str]]:
    """``vary`` and ``fixed`` of the posted form, and the columns where a number was expected."""
    vary, fixed, wrong = {}, {}, []
    for field in fields:
        column, numeric = field["name"], field["numeric"]
        read = _number if numeric else str
        try:
            if field["use"] == "range":
                spec = {k: _number(field[k].strip()) for k in ("min", "max") if field[k].strip()}
                if field["int"]:
                    spec["integer"] = True
                vary[column] = spec
            elif field["use"] == "choices":
                lines = field["choices"].splitlines()
                vary[column] = {"choices": [read(line) for line in lines if line.strip()]}
            elif field["use"] == "fixed":
                fixed[column] = read(field["fixed"]) if field["fixed"] else None
        except ValueError:
            wrong.append(column)
    return vary, fixed, wrong


def _mistake(posted, goal: str, value: str, classification: bool) -> tuple | None:
    """A common mistake of the posted form as ``(message key, column position or None)``, found
    without the model so that it never waits for a search; ``search_inputs`` checks the rest."""
    varied = [
        (int(name[4:]), use)
        for name in posted
        if name.startswith("use.") and len(name) <= 12 and name[4:].isdecimal()
        if (use := _text(posted, name)) in ("range", "choices")
    ]
    if not varied:
        return "input_search.nothing_varied", None
    for index, use in varied:
        if use == "choices":
            if not _text(posted, f"choices.{index}").strip():
                return "input_search.no_choice", index
            continue
        low, high = (_text(posted, f"{end}.{index}").strip() for end in ("min", "max"))
        if not low or not high:
            return "input_search.no_range", index
        try:
            if _number(low) > _number(high):
                return "input_search.min_over_max", index
        except ValueError:
            return "input_search.not_numbers", index
    if goal == "closest":
        try:
            number = _number(value.strip())
        except ValueError:
            return "input_search.no_value", None
        if classification and not 0 <= number <= 1:
            return "input_search.not_probability", None
    return None


def _view(request: Request, conn, ctx: Ctx, record: ModelRecord, posted) -> Response:
    """The form; with ``posted`` values, the search's result too."""
    dataset = _training_data(conn, ctx, record)
    goal, value, class_name, row = (
        _text(posted, name) for name in ("goal", "value", "class_name", "row")
    )
    view = {
        "record": record,
        "rows": dataset.n_rows if dataset else 0,
        "goals": GOALS,
        "goal": goal or GOALS[0],
        "value": value,
        "class_name": class_name,
        "row": row,
        "classes": [],
        "fields": [],
        "found": None,
    }
    error, status = None, 200
    mistake = None
    if posted is not None:
        mistake = _mistake(posted, goal, value, record.task == "classification")
    live = request.app.state.live_models
    try:
        with refusals():
            live.check(record)
            # a search holds the model for seconds, so only one runs at a time
            with (live.use if posted is None or mistake else live.search)(record) as model:
                if len(model.columns) > MAX_COLUMNS:
                    raise Refused("input_search.too_wide")
                classes = [str(k) for k in model.classes_] if model.classes_ is not None else []
                view["classes"] = classes
                if posted is None and len(classes) == 2:
                    view["class_name"] = classes[1]  # the positive class of the model's page
                schema = dataset.schema if dataset else []
                whole = {name for name, dtype in schema if dtype.startswith(("int", "uint"))}
                fields = [_blank(model, i, c, whole) for i, c in enumerate(model.columns)]
                view["fields"] = fields
                if posted is not None:
                    for field in fields:
                        for name in _FIELDS:
                            field[name] = _text(posted, f"{name}.{field['index']}")
                    if mistake:
                        key, index = mistake
                        named = index is not None and index < len(fields)
                        raise Refused(key, fields[index]["name"] if named else None)
                    vary, fixed, wrong = _request(fields, posted)
                    if wrong:
                        raise Refused("input_search.not_numbers", ", ".join(wrong))
                    base = None
                    if row.strip():
                        if dataset is None:
                            raise Refused("input_search.no_data")
                        text = row.strip()
                        at = (
                            int(text)
                            if text.isascii() and text.isdigit() and len(text) <= 12
                            else 0
                        )
                        if not 1 <= at <= dataset.n_rows:
                            raise Refused("input_search.no_row", f"1 - {dataset.n_rows}")
                        base = read_base_row(request.app.state.storage, dataset, at - 1, model)
                    view["found"] = search_inputs(
                        model,
                        vary,
                        goal=goal,
                        value=_number(value.strip()) if goal == "closest" else None,
                        class_name=class_name if view["classes"] else None,
                        fixed=fixed,
                        base=base,
                    )
    except Refused as e:
        error, status = (_WORDS.get(e.key, e.key), e.detail), 422
    return render(
        request, "input_search.html", ctx.auth, status=status, ctx=ctx, error=error, **view
    )


@router.get(PATH)
def input_search(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    return _view(request, conn, ctx, record, None)


@router.post(PATH)
@computes_only
def input_search_run(request: Request, conn: Conn, pid: str, mid: str, form: Posted) -> Response:
    ctx = action(request, conn, pid, _text(form, "csrf_token"), need="read")
    record = model_in(conn, ctx, mid)
    if form is None:
        raise UiError(400, "error.form")
    return _view(request, conn, ctx, record, form)
