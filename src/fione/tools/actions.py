"""Tools that start work, for MCP clients only and only while MCP's tools that change things are
on (``fione.switches.McpSwitches.writes``).

Each calls the service the REST route calls, as the token's user: the same checks, the same
write access to the project, the same job. The chat assistant never lists or calls them."""

import pyarrow as pa

from fione.auth.roles import Scope, can_access_project
from fione.engine.config import ALGORITHMS, TargetError
from fione.jobs.store import Job
from fione.models import aliases
from fione.models import service as models
from fione.modules import service as modules
from fione.projects import service as projects
from fione.tools.registry import Tool, ToolContext, ToolError, register_action

_ID = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}  # SQLite integers
_PROJECT = {"type": "string", "maxLength": 64}
_ALIAS = {"type": "string", "maxLength": 32, "description": "instead of model_id: its name"}
_NAME = {"type": "string", "maxLength": 100, "description": "optional name of the job"}


def _schema(properties: dict, required: list[str]) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _writable(ctx: ToolContext, project_id: str) -> None:
    """Unless the user may read the project, it does not exist for them; a reader is told."""
    projects.require_project(ctx.conn, project_id)
    if not can_access_project(ctx.conn, ctx.user, project_id, "read"):
        raise PermissionError("no read access")
    if not can_access_project(ctx.conn, ctx.user, project_id, "write"):
        raise ToolError("write access to the project is required")


def _name(args: dict) -> str | None:
    """The job's name as the REST routes take it: trimmed, and not empty when given."""
    name = args.get("name")
    if name is None:
        return None
    if not name.strip():
        raise ToolError("argument 'name' must not be empty")
    return name.strip()


def _queued(job: Job) -> dict:
    return {
        "job_id": job.id,
        "kind": job.kind,
        "status": job.status.value,
        "project_id": job.project_id,
        "next": (
            "call wait_for_job with this job_id until done is true; "
            "get_training_events shows progress"
        ),
    }


def _submit(ctx: ToolContext, project_id: str, submit) -> dict:
    """``submit()`` as the REST routes run it: a service's ``ValueError`` is a message for the
    user (an Arrow or encoding error is not), and so is a ``PermissionError`` without an errno;
    one with an errno is left to ``call_tool``, which reports it as not allowed."""
    _writable(ctx, project_id)
    try:
        return _queued(submit())
    except OverflowError:  # an id parameter beyond SQLite's integers
        raise ToolError("a parameter is out of range") from None
    except PermissionError as e:
        if e.errno is not None:
            raise
        raise ToolError(str(e)) from None
    except TargetError as e:
        if e.code == "single_row_class":  # its message names a label, which is a cell value
            raise ToolError("a class of the target has only 1 row; each needs at least 2") from None
        raise ToolError(str(e)) from None
    except ValueError as e:
        if isinstance(e, pa.ArrowException | UnicodeError):
            raise
        raise ToolError(str(e)) from None


def _start_training(ctx: ToolContext, args: dict) -> dict:
    return _submit(
        ctx,
        args["project_id"],
        lambda: models.submit_training(
            ctx.conn,
            ctx.storage,
            ctx.user,
            args["project_id"],
            args["dataset_id"],
            args["config"],
            name=_name(args),
            extra_dataset_ids=args.get("extra_dataset_ids"),
        ),
    )


def _picked(ctx: ToolContext, args: dict) -> int:
    """The model ``model_id`` or ``model_alias`` means, in a project the user may read."""
    try:
        return aliases.pick_model(
            ctx.conn, args["project_id"], args.get("model_id"), args.get("model_alias")
        )
    except aliases.AliasNotFound:
        raise ToolError("no model has this name") from None


def _retrain_model(ctx: ToolContext, args: dict) -> dict:
    def submit() -> Job:
        if models.get_model(ctx.conn, args["model_id"]).project_id != args["project_id"]:
            raise models.ModelNotFound(args["model_id"])
        return models.submit_retrain(
            ctx.conn,
            ctx.storage,
            ctx.user,
            args["model_id"],
            args["dataset_id"],
            name=_name(args),
        )

    return _submit(ctx, args["project_id"], submit)


def _start_batch_predict(ctx: ToolContext, args: dict) -> dict:
    return _submit(
        ctx,
        args["project_id"],
        lambda: models.submit_batch_predict(
            ctx.conn,
            ctx.user,
            args["project_id"],
            _picked(ctx, args),
            args["dataset_id"],
            include_columns=args.get("include_columns"),
            name=_name(args),
            include_contributions=args["include_contributions"],
        ),
    )


def _set_model_alias(ctx: ToolContext, args: dict) -> dict:
    _writable(ctx, args["project_id"])
    try:
        alias = aliases.set_alias(
            ctx.conn, ctx.user, args["project_id"], args["name"], args["model_id"]
        )
    except OverflowError:  # an id beyond SQLite's integers
        raise ToolError("a parameter is out of range") from None
    except ValueError as e:
        raise ToolError(str(e)) from None
    return {
        "name": alias.name,
        "model_id": alias.model_id,
        "previous_model_id": alias.previous_model_id,
    }


def _run_module(ctx: ToolContext, args: dict) -> dict:
    return _submit(
        ctx,
        args["project_id"],
        lambda: modules.submit_module(
            ctx.conn,
            ctx.user,
            args["project_id"],
            args["module_id"],
            args["dataset_id"],
            args["params"],
            name=_name(args),
        ),
    )


def _list_modules(ctx: ToolContext, args: dict) -> dict:
    return {
        "modules": [
            {"id": m.id, "name": m.name, "kind": m.kind, "params": m.params, "builtin": m.builtin}
            for m in modules.list_modules(ctx.conn)
        ]
    }


for _tool in (
    Tool(
        "list_modules",
        "The modules run_module can run (built-in and uploaded) with each one's parameter schema.",
        _schema({}, []),
        True,
        _list_modules,
    ),
    Tool(
        "start_training",
        "Queue AutoML training on a train dataset of a project; returns the job to follow. "
        "`config` is the training configuration (`target` is required); "
        "propose_training_config suggests one. It also takes `algorithms` or "
        "`exclude_algorithms` (names among " + ", ".join(ALGORITHMS) + "), `weight_column` "
        "(how much each row counts) and `monotone_constraints` ({column: 1 or -1}: the "
        "prediction never falls, or never rises, with the column; regression or two classes, "
        "there the probability of the class that sorts second). "
        "`additive`: true lets no two inputs meet in the model, a sum of one curve per input. "
        "`extra_dataset_ids` lists other train datasets "
        "of the project (with the target and the same columns) whose rows are only learned "
        "from, never validated.",
        _schema(
            {
                "project_id": _PROJECT,
                "dataset_id": _ID,
                "config": {"type": "object", "description": "the training configuration"},
                "extra_dataset_ids": {
                    "type": "array",
                    "items": _ID,
                    "description": "train datasets whose rows are only learned from",
                },
                "name": _NAME,
            },
            ["project_id", "dataset_id", "config"],
        ),
        False,
        _start_training,
        frozenset({Scope.TRAIN}),
    ),
    Tool(
        "start_batch_predict",
        "Queue a prediction of a dataset by a trained model of the same project; returns the job. "
        "When the dataset holds the target column too and the model did not learn from it, the "
        "job's result has `scores`, its metrics on those rows.",
        _schema(
            {
                "project_id": _PROJECT,
                "model_id": _ID,
                "model_alias": _ALIAS,
                "dataset_id": _ID,
                "include_columns": {
                    "type": "array",
                    "description": "input columns to copy next to the predictions",
                },
                "include_contributions": {"type": "boolean", "default": False},
                "name": _NAME,
            },
            ["project_id", "dataset_id"],
        ),
        False,
        _start_batch_predict,
    ),
    Tool(
        "run_module",
        "Queue a module over a dataset of a project; `params` follow the module's parameter "
        "schema (list_modules). Returns the job.",
        _schema(
            {
                "project_id": _PROJECT,
                "module_id": {"type": "string", "maxLength": 40},
                "dataset_id": _ID,
                "params": {"type": "object", "default": {}},
                "name": _NAME,
            },
            ["project_id", "module_id", "dataset_id"],
        ),
        False,
        _run_module,
    ),
    Tool(
        "retrain_model",
        "Queue a training on another train dataset with the settings a model was trained with; "
        "the new model records it as its parent. Names such as `production` stay where they are "
        "(set_model_alias moves them). Returns the job.",
        _schema(
            {"project_id": _PROJECT, "model_id": _ID, "dataset_id": _ID, "name": _NAME},
            ["project_id", "model_id", "dataset_id"],
        ),
        False,
        _retrain_model,
        frozenset({Scope.TRAIN}),
    ),
    Tool(
        "set_model_alias",
        "Point a name such as `production` at a trained model of the project; it moves from the "
        "model that had it, which is kept to go back to. Returns the name, model_id and "
        "previous_model_id.",
        _schema(
            {
                "project_id": _PROJECT,
                "name": {"type": "string", "maxLength": 32, "description": "a-z, 0-9, - and _"},
                "model_id": _ID,
            },
            ["project_id", "name", "model_id"],
        ),
        False,
        _set_model_alias,
    ),
):
    register_action(_tool)
