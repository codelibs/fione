"""Running a module on a dataset from the web UI: one form built from its parameter schema.

Nothing here knows a particular module. A field follows its property's type, ``enum``,
``default`` and ``column_of`` (see ``fione.schema``), and the two parameters the engine itself
names, ``other_dataset_id`` and ``module_model_id``, are choices of what the project holds. The
posted values go to ``submit_module`` as the API's ``params`` do; a job that failed leads back
to its form, filled in as it was, with the job's message.
"""

import re

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from starlette.datastructures import FormData

from fione.api.deps import Conn
from fione.api.schemas import job_out
from fione.jobs.store import JobStatus
from fione.modules import service as modules
from fione.modules.registry import TRAIN_FOR, redact
from fione.modules.service import ModuleInfo, ModuleNotFound
from fione.projects import service as projects
from fione.projects.service import Dataset, DatasetNotFound
from fione.web.access import Ctx, action, dataset_in, job_in, page
from fione.web.automl import Posted, _text
from fione.web.views import UiError, render

router = APIRouter(include_in_schema=False)

BASE = "/projects/{pid}/datasets/{did}/modules"
PREFIX = "p."  # a parameter's field, apart from the form's own (a parameter may be any name)
OTHER, MODEL = "other_dataset_id", "module_model_id"
_INTEGER = re.compile(r"-?[0-9]{1,18}")


def _field_kind(name: str, spec: dict) -> str:
    if name == OTHER:
        return "dataset"
    if name == MODEL:
        return "model"
    if spec["type"] == "boolean":
        return "bool"
    if "enum" in spec:
        return "enum"
    if "column_of" in spec:
        return "columns" if spec["type"] == "array" else "column"
    return {"string": "text", "array": "list"}.get(spec["type"], spec["type"])


def _shown(value) -> str | bool:
    """A parameter's value as its field holds it: a list is one item per line."""
    if isinstance(value, bool):
        return value
    if isinstance(value, list):
        return "\n".join(str(v) for v in value)
    return "" if value is None else str(value)


def _defaults(schema: dict) -> dict:
    return {
        name: bool(spec.get("default"))
        if spec["type"] == "boolean"
        else _shown(spec.get("default"))
        for name, spec in schema["properties"].items()
    }


def _number(text: str, kind: str):
    """``text`` as the number it says, else unchanged, so that the check of the arguments
    says what is wrong with it."""
    if _INTEGER.fullmatch(text.strip()):
        return int(text)
    if kind == "number":
        try:
            return float(text)
        except ValueError:
            pass
    return text


def _parse(schema: dict, form: FormData | None) -> tuple[dict, dict]:
    """``(params, values)`` of the posted form: the arguments as the API takes them, and what
    each field held, to show it again. An empty field is left out (the default applies)."""
    required = schema.get("required", [])
    params: dict = {}
    values: dict = {}
    for name, spec in schema["properties"].items():
        raw = form.get(PREFIX + name) if form is not None else None
        raw = raw.replace("\r\n", "\n") if isinstance(raw, str) else None
        if spec["type"] == "boolean":  # an unticked box is not posted: it says false
            params[name] = values[name] = raw is not None
            continue
        values[name] = raw or ""
        if raw is None:
            continue
        options = {str(o): o for o in spec.get("enum", [])}
        if spec["type"] == "array":
            lines = [line for line in raw.split("\n") if line]
            if lines or name not in required:
                params[name] = lines
        elif raw in options:
            params[name] = options[raw]
        elif raw == "":  # a required text may be empty (a value to write)
            if name in required and _field_kind(name, spec) == "text":
                params[name] = raw
        elif spec["type"] in ("integer", "number"):
            params[name] = _number(raw, spec["type"])
        else:
            params[name] = raw
    return params, values


def _module(conn, module_id: str) -> ModuleInfo:
    try:
        return modules.get_module(conn, module_id)
    except ModuleNotFound:
        raise UiError(404, "error.not_found") from None


def _fields(schema: dict, values: dict, names: list[str], other_names: list[str]) -> list[dict]:
    """What the template draws, one per parameter in the schema's order."""
    fields = []
    for name, spec in schema["properties"].items():
        kind = _field_kind(name, spec)
        value = values[name]
        options = []
        if kind in ("column", "columns"):
            options = other_names if spec["column_of"] == "other_dataset" else names
            if kind == "column" and value and value not in options:
                options = [value, *options]  # kept as the user had it
        elif kind == "enum":
            options = [str(o) for o in spec["enum"]]
            if "default" not in spec and "" not in options:
                options = ["", *options]
        fields.append(
            {
                "name": name,
                "kind": kind,
                "value": value,
                "options": options,
                "required": name in schema.get("required", []),
                "hint": str(spec.get("description", "")),
                "min": spec.get("minimum"),
                "max": spec.get("maximum"),
            }
        )
    return fields


def _form_view(
    request: Request,
    conn,
    ctx: Ctx,
    dataset: Dataset,
    module: ModuleInfo,
    values: dict,
    *,
    status: int = 200,
    error: str | None = None,
    detail: str | None = None,
) -> Response:
    properties = module.params["properties"]
    datasets = projects.list_datasets(conn, ctx.project.id)
    other = next((d for d in datasets if str(d.id) == values.get(OTHER)), None)
    trainer = TRAIN_FOR.get(module.id)
    models = (
        modules.list_module_models(conn, ctx.project.id, trainer) if MODEL in properties else []
    )
    names = [n for n, _ in dataset.schema]
    other_names = [n for n, _ in other.schema] if other else []
    return render(
        request,
        "module_run.html",
        ctx.auth,
        status=status,
        ctx=ctx,
        nav="projects",
        section="datasets",
        dataset=dataset,
        module=module,
        fields=_fields(module.params, values, names, other_names),
        datasets=datasets,
        models=models,
        trainer=trainer,
        names=names,
        other=other,
        # the other dataset's columns are offered, so it is chosen first, above the form
        other_first=any(s.get("column_of") == "other_dataset" for s in properties.values())
        and OTHER in properties,
        error=error,
        detail=detail,
    )


@router.get(BASE)
def module_list(request: Request, conn: Conn, pid: str, did: str) -> Response:
    ctx = page(request, conn, pid, "write")
    dataset = dataset_in(conn, ctx, did)
    return render(
        request,
        "module_pick.html",
        ctx.auth,
        ctx=ctx,
        nav="projects",
        section="datasets",
        dataset=dataset,
        modules=modules.list_modules(conn),
    )


@router.get(BASE + "/{module_id}")
def run_form(
    request: Request,
    conn: Conn,
    pid: str,
    did: str,
    module_id: str,
    job: str | None = None,
    other_dataset_id: str | None = None,
) -> Response:
    """The form; with ``job``, as that module job of this dataset was run."""
    ctx = page(request, conn, pid, "write")
    dataset = dataset_in(conn, ctx, did)
    module = _module(conn, module_id)
    values = _defaults(module.params)
    error = detail = None
    if job is not None:
        past = job_in(conn, ctx, job)
        ran = (past.kind, past.payload.get("module_id"), past.payload.get("dataset_id"))
        if ran != ("module", module.id, dataset.id):
            raise UiError(404, "error.not_found")
        given = past.payload.get("params", {})
        values |= {n: _shown(v) for n, v in given.items() if n in values}
        if past.status == JobStatus.FAILED:
            error, detail = "modules.error.job", job_out(past, admin=ctx.admin)["message"]
    if other_dataset_id is not None and OTHER in values:
        values[OTHER] = other_dataset_id
    return _form_view(request, conn, ctx, dataset, module, values, error=error, detail=detail)


@router.post(BASE + "/{module_id}")
def run(request: Request, conn: Conn, pid: str, did: str, module_id: str, form: Posted) -> Response:
    """Queue the module job; anything refused goes back to the form, with nothing queued."""
    ctx = action(request, conn, pid, _text(form, "csrf_token"))
    dataset = dataset_in(conn, ctx, did)
    module = _module(conn, module_id)
    params, values = _parse(module.params, form)

    def again(error: str, detail: str | None = None) -> Response:
        return _form_view(
            request,
            conn,
            ctx,
            dataset,
            module,
            values,
            status=422,
            error=error,
            detail=detail,
        )

    try:
        job = modules.submit_module(conn, ctx.auth.user, pid, module.id, dataset.id, params)
    except DatasetNotFound:
        return again("modules.error.dataset_gone")
    except ValueError as e:  # the arguments, and the trained model they name
        return again("modules.error.start", redact(str(e)))
    except PermissionError:
        raise UiError(403, "error.forbidden") from None
    return RedirectResponse(f"/projects/{pid}/jobs/{job.id}", 303)
