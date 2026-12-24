"""The MCP workflow tools: create a project, upload a dataset inline, follow and cancel jobs,
predict and search inputs, as the token's user with the access the REST routes ask for (create a
project as an editor, write to upload or cancel, read to look, predict or search). Like the other
action tools, they are for MCP clients only and only while MCP's tools that change things are on
(``fione.switches.McpSwitches.writes``); the chat never lists them."""

import io
import json
import shlex
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from fione.auth.roles import Role, Scope, can_access_project
from fione.engine.artifact import (
    IncompatibleModelError,
    UntrustedArtifactError,
    read_manifest,
)
from fione.engine.events import jsonable
from fione.jobs import store
from fione.jobs.store import TERMINAL, Job, JobStatus
from fione.models import aliases
from fione.models import service as models
from fione.models.live import Busy, TooLarge, Untrusted
from fione.models.service import ModelNotFound
from fione.modules.registry import redact
from fione.predict.batch import (
    ROW_NOTICES,
    PredictInputError,
    batch_predict,
    class_columns,
    instances_frame,
    row_warnings,
)
from fione.predict.search_inputs import (
    DEFAULT_CANDIDATES,
    DEFAULT_TRIALS,
    GOALS,
    MAX_CANDIDATES,
    MAX_TRIALS,
    TIME_LIMIT_SECS,
    read_base_row,
    search_inputs,
)
from fione.projects import run_tokens, upload_tokens
from fione.projects import service as projects
from fione.projects.ingest import IngestError, ingest_csv, ingest_error_message, read_dataset_rows
from fione.projects.service import DatasetType
from fione.tools.actions import _ID, _PROJECT, _schema, _writable
from fione.tools.builtin import _COLUMN, _dataset_block
from fione.tools.registry import (
    MAX_RESULT_BYTES,
    Tool,
    ToolContext,
    ToolError,
    clean_text,
    fits,
    register_action,
)

_MESSAGE_CHARS = 200
_NOTICE_COLUMNS = 10  # columns named by one notice in a job
MAX_WAIT_SECS = 15
_POLL_SECS = 0.5
_LISTED = 50  # jobs of one list_jobs call, the newest
# /mcp bodies are capped at 1 MiB; this leaves room for the JSON around the CSV text.
INLINE_UPLOAD_MAX_BYTES = 512 * 1024
_NAME_CHARS = 100  # a project or dataset name, as the REST routes allow
_UPLOAD_PATH = "/api/v1/uploads"  # routes_uploads, under the API prefix
_RUN_PATH = "/api/v1/runs"  # routes_runs, under the API prefix
_RUN_MARGIN_SECS = 120  # of a run beyond its training time: sending, proposing, predicting
_COLUMNS = {"type": "array", "items": {"type": "string"}}
MAX_PREDICT_ROWS = 1000
_PAGE_ROWS = 100  # rows of one get_predictions call unless asked for more or fewer
_SCALARS = (str, int, float, bool, type(None))


def _readable(ctx: ToolContext, project_id: str | None) -> None:
    """``PermissionError`` (or ``KeyError``, for a missing project) unless the user may read
    the project; a job without a project is for admins only."""
    if project_id is None:
        if ctx.user.role != Role.ADMIN:
            raise PermissionError("admin only")
        return
    projects.require_project(ctx.conn, project_id)
    if not can_access_project(ctx.conn, ctx.user, project_id, "read"):
        raise PermissionError("no read access")


def _job(ctx: ToolContext, job_id: int, need: Literal["read", "write"]) -> Job:
    """The job, resolved first and then authorized on its own project, as ``routes_jobs._job``
    does: a missing job and one the user may not read are the same refusal."""
    job = store.get_job(ctx.conn, job_id)
    if need == "write" and job.project_id is not None:
        _writable(ctx, job.project_id)
    else:
        _readable(ctx, job.project_id)
    return job


def _row_notices(ctx: ToolContext, job: Job) -> list[dict]:
    """What a batch prediction noticed about its rows: the columns, with shares of the rows but
    none of their values (the notices' messages can hold the training ranges)."""
    found = []
    for _, event in store.events_since(ctx.conn, job.id):
        if event.type != "notice" or event.data.get("kind") not in ROW_NOTICES:
            continue
        columns = [
            {"column": clean_text(c["column"])}
            | {k: round(c[k], 2) for k in ("share", "trained", "now") if k in c}
            for c in event.data["columns"]
        ]
        notice = {"kind": event.data["kind"], "columns": columns[:_NOTICE_COLUMNS]}
        if "auc" in event.data:
            notice["auc"] = event.data["auc"]
        if len(columns) > _NOTICE_COLUMNS:
            notice["more_columns"] = len(columns) - _NOTICE_COLUMNS
        found.append(notice)
    return found


def _describe(ctx: ToolContext, job: Job) -> dict:
    """What a client needs to follow a job. The failure message can quote the user's data (a
    class label, a cell), so it is shown only where cell values may be."""
    result = None
    if job.result is not None:
        result = jsonable({k: v for k, v in job.result.items() if k != "key"})
    described = {
        "job_id": job.id,
        "kind": clean_text(job.kind),
        "status": job.status.value,
        "project_id": job.project_id,
        "message": clean_text(redact(job.message), _MESSAGE_CHARS)
        if job.message and ctx.allow_samples
        else None,
        "result": result,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }
    if job.message and not ctx.allow_samples:
        described["message_hidden"] = True
    if job.kind == "batch_predict" and (notices := _row_notices(ctx, job)):
        described["notices"] = notices
    return described


def _get_job(ctx: ToolContext, args: dict) -> dict:
    return _describe(ctx, _job(ctx, args["job_id"], "read"))


def _wait_for_job(ctx: ToolContext, args: dict) -> dict:
    job = _job(ctx, args["job_id"], "read")
    timeout = args["timeout_secs"]
    start = time.monotonic()
    while job.status not in TERMINAL:
        left = timeout - (time.monotonic() - start)
        if left <= 0:
            break
        time.sleep(min(_POLL_SECS, left))
        job = store.get_job(ctx.conn, job.id)
    return {
        **_describe(ctx, job),
        "waited_secs": round(time.monotonic() - start, 1),
        "done": job.status in TERMINAL,
    }


def _list_jobs(ctx: ToolContext, args: dict) -> dict:
    status = JobStatus(args["status"]) if "status" in args else None
    if "project_id" in args:
        _readable(ctx, args["project_id"])
        ids = [args["project_id"]]
    else:
        ids = [p.id for p in projects.list_projects(ctx.conn, ctx.user)]
    found = [
        job for pid in ids for job in store.list_jobs(ctx.conn, pid, status=status, limit=_LISTED)
    ]
    found.sort(key=lambda j: (j.created_at, j.id), reverse=True)
    return {
        "jobs": [
            {
                "job_id": job.id,
                "kind": clean_text(job.kind),
                "status": job.status.value,
                "project_id": job.project_id,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "finished_at": job.finished_at,
            }
            for job in found[:_LISTED]
        ]
    }


def _cancel_job(ctx: ToolContext, args: dict) -> dict:
    job = _job(ctx, args["job_id"], "write")
    if job.status in TERMINAL:
        raise ToolError("the job has already finished")
    if ctx.cancel is None:
        raise ToolError("cancelling is not available")
    return _describe(ctx, ctx.cancel(job))


def _create_project(ctx: ToolContext, args: dict) -> dict:
    try:
        project = projects.create_project(ctx.conn, ctx.user, args["name"])
    except (PermissionError, ValueError) as e:  # fixed texts: no data in them
        raise ToolError(str(e)) from None
    return {"project_id": project.id, "name": clean_text(project.name, _NAME_CHARS)}


def _dataset_name(args: dict) -> str:
    name = args["name"].strip()
    if not 1 <= len(name) <= _NAME_CHARS:
        raise ToolError(f"name must be 1-{_NAME_CHARS} characters")
    return name


def _upload_dataset(ctx: ToolContext, args: dict) -> dict:
    _writable(ctx, args["project_id"])
    name = _dataset_name(args)
    try:
        data = args["csv_text"].encode()
    except UnicodeEncodeError:
        raise ToolError("csv_text is not valid text") from None
    if len(data) > INLINE_UPLOAD_MAX_BYTES:
        raise ToolError(
            f"csv_text is over {INLINE_UPLOAD_MAX_BYTES // 1024} KiB of UTF-8; "
            "use create_upload_url for a larger file"
        )
    try:
        dataset = ingest_csv(
            ctx.storage,
            ctx.conn,
            args["project_id"],
            name,
            DatasetType(args["type"]),
            io.BytesIO(data),
            max_bytes=INLINE_UPLOAD_MAX_BYTES,
        )
    except IngestError as e:
        raise ToolError(ingest_error_message(e)) from None
    return {
        **_dataset_block(dataset),
        "schema": [{"name": clean_text(n), "type": clean_text(t)} for n, t in dataset.schema],
    }


def _create_upload_url(ctx: ToolContext, args: dict) -> dict:
    _writable(ctx, args["project_id"])
    name = _dataset_name(args)
    if ctx.base_url is None:
        raise ToolError("upload URLs are not available")
    token = upload_tokens.create(
        ctx.conn, ctx.user.id, args["project_id"], name, DatasetType(args["type"])
    )
    url = f"{ctx.base_url}{_UPLOAD_PATH}/{token}"
    return {
        "url": url,
        "method": "PUT",
        "expires_in": upload_tokens.TTL_SECS,
        "example": f"curl -T file.csv '{url}'",
    }


def _file_name(args: dict, key: str, default: str) -> str:
    """A file name the command can hold: curl reads quotes, commas and semicolons in ``-F``."""
    name = args.get(key, default)
    if not name or name.startswith("-") or any(c in '",;' or not c.isprintable() for c in name):
        raise ToolError(
            f"{key} must be a file path that does not start with '-' and has no quotes, "
            "commas or semicolons"
        )
    return name


def _run_command(url: str, train: str, predict: str, output: str) -> str:
    """One line for a POSIX shell: send the files, wait for the predictions, save them and
    print what was learned. Running it again waits for and fetches the same run."""
    part = shlex.quote(f"{output}.part")
    return (
        f"U={shlex.quote(url)}; "
        f"curl -sS -F {shlex.quote(f'train=@{train}')} -F {shlex.quote(f'predict=@{predict}')} "
        '"$U"; echo; '
        f"while c=$(curl -sS -o {part} -w '%{{http_code}}' \"$U/predictions.csv\" || echo 000) "
        '&& [ "$c" = 202 ]; do sleep 5; done; '
        f'if [ "$c" = 200 ]; then mv {part} {shlex.quote(output)}; else rm -f {part}; fi; '
        'curl -sS "$U"; [ "$c" = 200 ]'
    )


def _train_and_predict(ctx: ToolContext, args: dict) -> dict:
    train = _file_name(args, "train_file", "train.csv")
    predict = _file_name(args, "predict_file", "test.csv")
    output = _file_name(args, "output_file", "predictions.csv")
    if ctx.base_url is None:
        raise ToolError("one-time URLs are not available")
    if "project_id" in args:
        project_id = args["project_id"]
        _writable(ctx, project_id)
    else:
        name = f"Predict {args['target']}"[:_NAME_CHARS]
        project_id = _create_project(ctx, {"name": name})["project_id"]
    runtime = args.get("max_runtime_secs", run_tokens.DEFAULT_RUNTIME_SECS)
    keys = (
        "target",
        "sort_metric",
        "positive_class",
        "time_column",
        "ignored_columns",
        "id_columns",
    )
    spec = {k: args[k] for k in keys if k in args} | {"max_runtime_secs": runtime}
    token = run_tokens.create(ctx.conn, ctx.user.id, project_id, spec)
    limit = runtime + _RUN_MARGIN_SECS
    return {
        "project_id": project_id,
        "command": _run_command(f"{ctx.base_url}{_RUN_PATH}/{token}", train, predict, output),
        "time_limit_secs": limit,
        "next": (
            "run command as it is in a POSIX shell with curl, where the files are, with a time "
            f"limit of at least {limit} seconds; it saves the predictions to the output file and "
            "prints the validation scores and the columns used and left out. If it is cut off, "
            "run it again. When it prints the scores, the run is complete: report them, and the "
            "warnings, as they are. The URL in it is private"
        ),
    }


def _model(ctx: ToolContext, project_id: str, model_id: int) -> models.ModelRecord:
    """The model, resolved first and then authorized on its project, as ``routes_models._model``
    does; one that belongs to another project does not exist here."""
    _readable(ctx, project_id)
    record = models.get_model(ctx.conn, model_id)
    if record.project_id != project_id:
        raise PermissionError("the model belongs to another project")
    return record


def _cell(value):
    """A prediction as plain JSON data; text (a class label) passes through ``clean_text``."""
    value = jsonable(value)
    return clean_text(value) if isinstance(value, str) else value


def _rows(rows: list) -> list[dict]:
    if not rows:
        raise ToolError("argument 'rows' must have at least 1 item")
    for i, row in enumerate(rows):
        if not all(isinstance(v, _SCALARS) for v in row.values()):
            raise ToolError(f"row {i} has a value that is not a number, text, true, false or null")
    return rows


@contextmanager
def _loaded(
    ctx: ToolContext, record: models.ModelRecord, instead: str, *, search: bool = False
) -> Iterator:
    """The record's model among the ones loaded in the web process, its refusals and the
    input's as tool errors; ``instead`` says what to do about a model that is not loaded."""
    if ctx.live_models is None:
        raise ToolError("predictions are not available")
    try:
        live = ctx.live_models
        with (live.search if search else live.use)(record) as model:
            yield model
    except Untrusted:
        raise ToolError(f"this model is an import this install did not sign{instead}") from None
    except Busy:
        raise ToolError("the model is busy with another request; try again shortly") from None
    except TooLarge:
        raise ToolError(f"this model is too large to predict here{instead}") from None
    except ModelNotFound:
        raise ToolError("the model's files are gone") from None
    except UntrustedArtifactError:
        raise ToolError("the model's files failed verification") from None
    except (IncompatibleModelError, PredictInputError) as e:
        raise ToolError(clean_text(e, 200)) from None


def _predict(ctx: ToolContext, args: dict) -> dict:
    _readable(ctx, args["project_id"])
    try:
        model_id = aliases.pick_model(
            ctx.conn, args["project_id"], args.get("model_id"), args.get("model_alias")
        )
    except aliases.AliasNotFound:
        raise ToolError("no model has this name") from None
    except ValueError as e:
        raise ToolError(str(e)) from None
    record = _model(ctx, args["project_id"], model_id)
    rows = _rows(args["rows"])
    with _loaded(ctx, record, "; use start_batch_predict") as model:
        frame = instances_frame(model, rows, "row")
        predictions = batch_predict(model, frame, [])
        warned = row_warnings(model, frame)
    result = {
        "predictions": [
            {clean_text(name): _cell(value) for name, value in row.items()}
            for row in predictions.to_dict("records")
        ]
    }
    for row, found in zip(result["predictions"], warned, strict=True):
        if found:
            row["warnings"] = [{**w, "column": clean_text(w["column"])} for w in found]
    if not fits(result, ctx.max_result_bytes):  # never a silent cut: the rows are not stored
        limit = min(ctx.max_result_bytes, MAX_RESULT_BYTES)
        fitting = max(1, len(rows) * limit * 9 // 10 // len(json.dumps(result)))
        raise ToolError(
            f"the predictions of {len(rows)} rows would not fit in {limit // 1024} KiB; "
            f"send about {fitting} rows at a time, or use start_batch_predict "
            "(upload_dataset or create_upload_url first) for more"
        )
    return result


def _search_inputs(ctx: ToolContext, args: dict) -> dict:
    record = _model(ctx, args["project_id"], args["model_id"])
    dataset = None
    if "dataset_id" in args:
        dataset = projects.get_dataset(ctx.conn, args["dataset_id"])
        if dataset.project_id != record.project_id:
            raise PermissionError("the dataset belongs to another project")
    with _loaded(ctx, record, "", search=True) as model:
        base = None
        if dataset is not None:
            base = read_base_row(ctx.storage, dataset, args["row"], model)
        found = search_inputs(
            model,
            args["vary"],
            goal=args["goal"],
            value=args.get("value"),
            class_name=args.get("class_name"),
            fixed=args["fixed"],
            base=base,
            trials=args["trials"],
            candidates=args["candidates"],
        )
    held = found.pop("held")
    result = {
        **found,
        "target": clean_text(found["target"]),
        "candidates": [
            {
                "inputs": {clean_text(c): _cell(v) for c, v in best["inputs"].items()},
                "prediction": best["prediction"],
            }
            for best in found["candidates"]
        ],
        "typical_columns": [clean_text(c) for c in found["typical_columns"]],
        "warnings": [
            {
                "kind": w["kind"],
                "column": clean_text(w["column"]),
                "message": clean_text(w["message"], _MESSAGE_CHARS),
            }
            for w in found["warnings"]
        ],
    }
    if ctx.allow_samples:
        result["held"] = {clean_text(c): _cell(v) for c, v in held.items()}
    else:  # values of the data: of the base row, and the typical ones of the training rows
        result["held_hidden"] = True
    return result


def _prediction_columns(ctx: ToolContext, job: Job, dataset: projects.Dataset) -> list[str]:
    """The names of the columns the batch job wrote for the model's predictions, as the model
    names them (the manifest is read, no model is loaded). The result may also hold input
    columns copied by ``include_columns`` and contributions, which this does not name."""
    try:
        record = models.get_model(ctx.conn, job.payload["model_id"])
        if record.project_id != job.project_id:
            raise KeyError
    except KeyError:
        raise ToolError("the model that made these predictions no longer exists") from None
    try:
        names = class_columns(read_manifest(ctx.storage, record.storage_prefix).classes)
    except UntrustedArtifactError:
        raise ToolError("the model's files are not readable") from None
    if not set(names) <= {name for name, _ in dataset.schema}:
        raise ToolError("the dataset does not hold this model's prediction columns")
    return names


def _get_predictions(ctx: ToolContext, args: dict) -> dict:
    _readable(ctx, args["project_id"])
    dataset = projects.get_dataset(ctx.conn, args["dataset_id"])
    if dataset.project_id != args["project_id"]:
        raise PermissionError("the dataset belongs to another project")
    job = store.producer_of(ctx.conn, dataset.id)
    if job is None or job.project_id != dataset.project_id:
        raise ToolError("the dataset is not the result of a batch prediction")
    names = _prediction_columns(ctx, job, dataset)
    try:
        frame = read_dataset_rows(ctx.storage, dataset, args["offset"], args["limit"], names)
    except KeyError:  # the file is gone from storage
        raise ToolError("the file of these predictions is gone") from None
    rows = [[_cell(v) for v in row] for row in frame.itertuples(index=False, name=None)]
    result = {
        "columns": [clean_text(name) for name in names],
        "rows": rows,
        "offset": args["offset"],
        "n_rows": dataset.n_rows,
    }
    while not fits(result, ctx.max_result_bytes):  # fewer rows, never fewer columns
        if len(rows) <= 1:
            raise ToolError("a row of predictions is too large to return")
        del rows[len(rows) - max(1, len(rows) // 10) :]
        result["truncated"] = True
    return result


for _tool in (
    Tool(
        "train_and_predict",
        "Train on one CSV file and predict the rows of another, in one command: returns a shell "
        "command that sends both files to a one-time URL, waits, saves the predictions as CSV "
        "(the columns `predict`, then `p_<class>` of each class or a number's "
        "`predict_lower` and `predict_upper`, then the id columns, or every "
        "column of the file to predict when it has none) and prints the validation scores and "
        "the columns used and left out. Columns the file to predict "
        "lacks or holds no value in are left out. No other tool is needed. Send the files as "
        "they are: a date column gives its weekday and month (and its hour, when it has a time of "
        "day) and, when the rows to predict are later, the time order, and ids, empty and "
        "constant columns are left out, so preparing columns first is not needed. One run is "
        "enough: its warnings say how far the scores hold and are no reason to run again. "
        "ignored_columns is for a column that will not exist when predicting for real. "
        "A target of several values is sent as it is, not recoded to two: the predictions have "
        "the probability `p_<class>` of each class, and when the goal asks for one of the "
        "values, give it as positive_class: the summary gives its AUC against the others and "
        "its column. "
        "Makes a new project unless project_id is given. The URL "
        f"takes the files for {run_tokens.START_TTL_SECS // 60} minutes.",
        _schema(
            {
                "target": {**_COLUMN, "description": "the column to predict"},
                "train_file": {"type": "string", "default": "train.csv"},
                "predict_file": {"type": "string", "default": "test.csv"},
                "output_file": {"type": "string", "default": "predictions.csv"},
                "project_id": _PROJECT,
                "sort_metric": {
                    "type": "string",
                    "description": "the score the goal names (auc, rmse, f1, ...)",
                },
                "positive_class": {
                    "type": "string",
                    "minLength": 1,
                    "description": "of a target of several values, the one whose probability "
                    "the goal asks for: the summary gives its AUC against the others and the "
                    "column p_<value> that holds it. The target is not recoded",
                },
                "time_column": {
                    **_COLUMN,
                    "description": "a date or time column, when the rows to predict are later",
                },
                "ignored_columns": {**_COLUMNS, "description": "more columns not to learn from"},
                "id_columns": {
                    **_COLUMNS,
                    "description": "columns of the file to predict to copy into the predictions",
                },
                "max_runtime_secs": {
                    "type": "integer",
                    "minimum": 30,
                    "maximum": 3600,
                    "default": run_tokens.DEFAULT_RUNTIME_SECS,
                    "description": "the training time limit in seconds. The default is enough for "
                    "most files: more time adds little to the score, and a command that runs for "
                    "more than 5 minutes makes a client pay again for the context its cache lost",
                },
            },
            ["target"],
        ),
        False,
        _train_and_predict,
        frozenset({Scope.WRITE, Scope.TRAIN}),
    ),
    Tool(
        "create_project",
        "Create a project that you own; returns its project_id.",
        _schema({"name": {"type": "string", "maxLength": _NAME_CHARS}}, ["name"]),
        False,
        _create_project,
    ),
    Tool(
        "upload_dataset",
        "Add a dataset to a project from CSV text (or JSON Lines, one object per line) sent "
        "inline in csv_text (type train, test or predict), "
        f"at most {INLINE_UPLOAD_MAX_BYTES // 1024} KiB; use create_upload_url for larger "
        "files. Returns the dataset: id, row and column counts, column names and types.",
        _schema(
            {
                "project_id": _PROJECT,
                "name": {"type": "string", "maxLength": _NAME_CHARS},
                "type": {"type": "string", "enum": [t.value for t in DatasetType]},
                "csv_text": {"type": "string"},
            },
            ["project_id", "name", "type", "csv_text"],
        ),
        False,
        _upload_dataset,
    ),
    Tool(
        "create_upload_url",
        "Make a one-time URL for adding a dataset (type train, test or predict) to a project "
        "from a CSV, JSON (an array of objects, or JSON Lines), Excel (.xlsx, first sheet) or "
        "Parquet file, as it is or compressed with gzip, of any size up to the server's upload "
        "limit (counted unpacked), or from a ZIP of documents (.txt, .md, .pdf, .docx): one row "
        "per document with its path, top folder and text, and `skipped` in the answer counts "
        "the files not read. It is valid for "
        f"{upload_tokens.TTL_SECS // 60} minutes and for one successful upload: send the file "
        "with the `example` command (an HTTP PUT of the raw file, no credentials needed); the "
        "answer is the dataset. Needs a shell; without one use upload_dataset for small files. "
        "Keep the URL private.",
        _schema(
            {
                "project_id": _PROJECT,
                "name": {"type": "string", "maxLength": _NAME_CHARS},
                "type": {"type": "string", "enum": [t.value for t in DatasetType]},
            },
            ["project_id", "name", "type"],
        ),
        False,
        _create_upload_url,
    ),
    Tool(
        "predict",
        f"Predict rows now with a trained model of a project, given as model_id or as model_alias "
        f"such as `production` (1 to {MAX_PREDICT_ROWS} rows, each "
        "an object with a value for every column the model reads; other keys are ignored). "
        "Returns one prediction per row, in order: `predict` and, for classification, the "
        "probability `p_<class>` of each class; a number may have the 90% range "
        "`predict_lower` to `predict_upper`. A row unlike the training rows also has "
        "`warnings`, a list of `column` and `problem` (`unseen_value` or `outside_range`). "
        "The rows are not stored; an error for a bad "
        "value may name up to 3 of the values you sent. The result must fit in 32 KiB (a few "
        "hundred rows of a 3-class model; a larger batch is "
        "refused with the number of rows that fits). For more rows use upload_dataset or "
        "create_upload_url, then start_batch_predict and get_predictions.",
        _schema(
            {
                "project_id": _PROJECT,
                "model_id": _ID,
                "model_alias": {"type": "string", "maxLength": 32},
                "rows": {
                    "type": "array",
                    "items": {"type": "object"},
                    "maxItems": MAX_PREDICT_ROWS,
                },
            },
            ["project_id", "rows"],
        ),
        False,
        _predict,
        frozenset({Scope.READ}),  # nothing is stored
    ),
    Tool(
        "search_inputs",
        "Search for input values that make a trained model's prediction as high or as low as "
        "possible, or as close as possible to a value; for a classification, the probability of "
        "class_name. vary names the columns to search, each with its range or choices; every "
        "other column holds its `fixed` value, else that of row `row` of dataset_id, else a "
        "typical value of the training rows (typical_columns; those held values are not "
        "returned). Returns the best distinct candidates (the varied values and the "
        f"prediction), and warnings. Tries at most `trials` rows within {TIME_LIMIT_SECS:g} "
        "seconds. A found value is what the model predicts, not proof of what will happen.",
        _schema(
            {
                "project_id": _PROJECT,
                "model_id": _ID,
                "vary": {
                    "type": "object",
                    "description": 'column -> {"min": 0, "max": 10, "integer": false} '
                    'or {"choices": ["a", "b"]}',
                },
                "goal": {"type": "string", "enum": list(GOALS)},
                "value": {"type": "number", "description": "with the goal closest"},
                "class_name": {
                    "type": "string",
                    "description": "of a classification, the class whose probability counts",
                },
                "fixed": {"type": "object", "description": "column -> value", "default": {}},
                "dataset_id": {**_ID, "description": "a dataset to take a base row from"},
                "row": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 2**63 - 1,
                    "default": 0,
                    "description": "the base row of dataset_id, from 0",
                },
                "trials": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TRIALS,
                    "default": DEFAULT_TRIALS,
                },
                "candidates": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_CANDIDATES,
                    "default": DEFAULT_CANDIDATES,
                },
            },
            ["project_id", "model_id", "vary", "goal"],
        ),
        False,
        _search_inputs,
        frozenset({Scope.READ}),  # nothing is stored
    ),
    Tool(
        "get_predictions",
        "Read the predictions of a finished start_batch_predict: pass the result dataset_id "
        "from its job. Returns `columns` (`predict` and `p_<class>`) and `rows` from `offset` "
        "(row number = offset + position), `limit` rows at most, fewer when the result would be "
        "too large (`truncated`: continue from offset + number of rows returned). The input "
        "columns copied with include_columns are never returned.",
        _schema(
            {
                "project_id": _PROJECT,
                "dataset_id": _ID,
                "offset": {"type": "integer", "minimum": 0, "maximum": 2**63 - 1, "default": 0},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PREDICT_ROWS,
                    "default": _PAGE_ROWS,
                },
            },
            ["project_id", "dataset_id"],
        ),
        True,
        _get_predictions,
    ),
    Tool(
        "get_job",
        "The status of a job (queued, running, done, failed, cancelled) and, once it has "
        "finished, its result (training: model_id; batch prediction: dataset_id).",
        _schema({"job_id": _ID}, ["job_id"]),
        True,
        _get_job,
    ),
    Tool(
        "wait_for_job",
        f"As get_job, but waits up to timeout_secs (at most {MAX_WAIT_SECS}) for the job to "
        "finish; `done` says whether it has. Call it again while it is false.",
        _schema(
            {
                "job_id": _ID,
                "timeout_secs": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_WAIT_SECS,
                    "default": 10,
                },
            },
            ["job_id"],
        ),
        True,
        _wait_for_job,
    ),
    Tool(
        "list_jobs",
        f"The newest jobs (at most {_LISTED}), newest first, of one project or of every project "
        "you can read, without jobs that belong to no project (get_job shows those to an "
        "administrator); optionally only those with one status.",
        _schema(
            {
                "project_id": _PROJECT,
                "status": {"type": "string", "enum": [s.value for s in JobStatus]},
            },
            [],
        ),
        True,
        _list_jobs,
    ),
    Tool(
        "cancel_job",
        "Cancel a queued or running job of a project you may change; a finished job cannot be "
        "cancelled.",
        _schema({"job_id": _ID}, ["job_id"]),
        False,
        _cancel_job,
    ),
):
    register_action(_tool)
