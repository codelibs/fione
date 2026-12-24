"""The one-time URL of ``train_and_predict``.

``POST /runs/{token}`` takes the multipart files ``train`` and ``predict``, trains with the
configuration the proposal gives (the file to predict counts as test data, so columns it lacks
or holds no value in are left out) and answers at once. ``GET /runs/{token}/predictions.csv`` is
202 until the predictions are ready, queueing the batch prediction once the training is done;
``GET /runs/{token}`` says the same in words, and in the end what was learned. No request waits
for a job. No ``Authorization`` header or cookie is needed: the token is the credential, and
every token that will not be used gets the same 404.
"""

import re

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from fione import history
from fione.api.deps import Conn
from fione.api.downloads import attachment, content_disposition
from fione.api.errors import ApiError, not_found
from fione.api.routes_datasets import ingest_upload
from fione.auth import service as auth_service
from fione.auth.roles import can_access_project
from fione.jobs import store
from fione.projects import run_tokens
from fione.projects import service as projects
from fione.projects.ingest import (
    IngestError,
    export_csv,
    ingest_error_message,
    one_line,
    skipped_documents,
)
from fione.projects.service import DatasetType
from fione.switches import mcp_switches
from fione.tools.builtin import EMPTY_TEST_MIN_ROWS, SHIFT_ADVICE, _empty_columns
from fione.tools.registry import ToolContext, ToolError, call_tool, clean_text

router = APIRouter(prefix="/runs", tags=["runs"])

MAX_ID_COLUMNS = 10
# The notices of a batch prediction that name only columns and numbers; others may quote values.
KNOWN_NOTICES = ("columns_emptier", "inputs_outside", "categories_unseen")
_SHOWN_COLUMNS = 40
_SHOWN_WARNINGS = 10
_WARNING_CHARS = 400
_SHOWN_METRICS = 4
_CLASS_AUC = re.compile(r"auc_class\[(\d+)\]")  # the AUC of the class at that position


def _access(request: Request, conn, token: str):
    """The run of ``token`` and its user, if the user may still write to its project."""
    if not mcp_switches(conn, request.app.state.settings).writes:
        raise not_found("run not found")
    run = run_tokens.find(conn, token)
    if run is None:
        raise not_found("run not found")
    user = auth_service.get_user(conn, run.user_id)
    if user is None or not can_access_project(conn, user, run.project_id, "write"):
        raise not_found("run not found")
    history.note_user(request, user, run.project_id)
    return run, user


def _context(request: Request, conn, run, user) -> ToolContext:
    return ToolContext(
        conn=conn,
        storage=request.app.state.storage,
        user=user,
        allow_samples=False,
        project_id=run.project_id,
        via="mcp",
    )


def _start(ctx: ToolContext, run, train, test) -> None:
    """Propose the configuration, queue the training and remember what was decided."""
    spec = run.spec
    asked = {k: spec[k] for k in ("sort_metric", "time_column") if k in spec}
    runtime = spec.get("max_runtime_secs", run_tokens.DEFAULT_RUNTIME_SECS)
    notes: list[str] = []
    args = {"dataset_id": train.id, "target": spec["target"], "max_runtime_secs": runtime}
    try:
        proposal = call_tool("propose_training_config", {**args, **asked}, ctx)
    except ToolError as e:
        if "time_column" not in asked:
            raise
        # a time column that cannot order the rows is the client's slip: the run goes on with
        # the one the proposal finds, and says so
        asked.pop("time_column")
        proposal = call_tool("propose_training_config", {**args, **asked}, ctx)
        notes.append(
            f"time_column '{clean_text(spec['time_column'])}' was not used: {clean_text(e, 200)}"
        )
    config = dict(proposal["config"])
    config["max_runtime_secs"] = runtime
    suggested = proposal["ignored_suggestions"]
    left_out = {s["column"]: s["reason"] for s in suggested}
    ignored = list(config.get("ignored_columns") or [])
    inputs = [name for name, _ in train.schema if name != config["target"]]
    held = [name for name, _ in test.schema]
    # The proposal looks at every test dataset of the project; this run is about its own file.
    rows, empty = _empty_columns(ctx.storage, test, [n for n in inputs if n in held])
    if rows < EMPTY_TEST_MIN_ROWS:  # too few rows to say a column is empty
        empty = {}
    own = {n: "not in the file to predict" for n in inputs if n not in held}
    own |= {n: "empty in the test data" for n, is_empty in empty.items() if is_empty}
    # As the file's header may write them: the uploaded names are on one line.
    asked_out = [one_line(n) for n in spec.get("ignored_columns", [])]
    columns = {name for name, _ in train.schema}
    if missing := [n for n in asked_out if n not in columns]:
        notes.append(f"ignored_columns {_quoted(missing)} are not in the training file")
    if config["target"] in asked_out:
        notes.append("ignored_columns names the target, which is learned and not left out")
    for name in asked_out:
        if name in inputs:
            own[name] = "asked for"
    for name, reason in own.items():
        if name not in ignored:
            ignored.append(name)
        left_out.setdefault(name, reason)
    config["ignored_columns"] = ignored
    ids = spec.get("id_columns")
    ids = None if ids is None else [one_line(n) for n in ids]
    if ids is not None and (unknown := [n for n in ids if n not in held]):
        notes.append(f"id_columns {_quoted(unknown)} are not in the file to predict")
        ids = [n for n in ids if n in held] or None  # none of them: the ids Fione finds
    if ids is None:
        named = [s["column"] for s in suggested if s["code"] == "id"]
        ids = [n for n in held if n not in inputs and n != config["target"]]
        ids += [n for n in held if n in named and n not in ids]
    job = call_tool(
        "start_training",
        {"project_id": run.project_id, "dataset_id": train.id, "config": config},
        ctx,
        actions=True,
    )
    report = {
        "notes": notes,
        "time_column": config.get("time_column"),
        "max_runtime_secs": runtime,
        "predict_dataset_id": test.id,
        "id_columns": ids[:MAX_ID_COLUMNS],
        "used": [n for n in inputs if n not in ignored],
        "left_out": left_out,
        # the client is not asked to run again with columns left out: that is its choice to make
        "warnings": [_without_advice(w["message"]) for w in proposal.get("warnings", [])],
    }
    run_tokens.started(ctx.conn, run.id, job["job_id"], report)


@router.post("/{token}", status_code=202, response_class=PlainTextResponse)
async def send_files(token: str, request: Request, conn: Conn) -> str:
    # the body is read only after the token is checked
    run, user = await run_in_threadpool(_access, request, conn, token)
    if not await run_in_threadpool(run_tokens.claim_start, conn, run.id):
        raise ApiError(409, "already_sent", "the files of this run were already sent")
    made, not_read = [], ""
    try:
        async with request.form(max_files=2, max_fields=2) as form:
            files = [form.get("train"), form.get("predict")]
            if not all(isinstance(f, UploadFile) for f in files):
                raise ApiError(422, "missing_file", "send the files 'train' and 'predict'")
            for upload, name, type_ in zip(
                files, ("train", "predict"), (DatasetType.TRAIN, DatasetType.TEST), strict=True
            ):
                try:
                    made.append(
                        await ingest_upload(request, conn, run.project_id, name, type_, upload)
                    )
                except IngestError as e:
                    message = f"the file '{name}': {ingest_error_message(e)}"
                    raise ApiError(422, "invalid_csv", message) from None
        for name, dataset in zip(("train", "predict"), made, strict=True):
            skipped = await run_in_threadpool(skipped_documents, request.app.state.storage, dataset)
            if skipped:  # a ZIP of documents
                not_read += f"; the file '{name}': documents not read: {sum(skipped.values())}"
        try:
            await run_in_threadpool(_start, _context(request, conn, run, user), run, *made)
        except ToolError as e:
            raise ApiError(422, "refused", str(e)) from None
    except BaseException:  # no training: take the files back out and let them be sent again
        for dataset in made:
            projects.delete_dataset(conn, request.app.state.storage, dataset.id)
        run_tokens.release_start(conn, run.id)
        raise
    return f"received; training{not_read}\n"


def _failed(request: Request, run, job, what: str) -> tuple[int, str]:
    base = request.app.state.settings.public_url or str(request.base_url).rstrip("/")
    page = f"{base}/projects/{run.project_id}/jobs/{job.id}"
    return 422, f"the {what} {job.status.value}; the job page says why: {page}\n"


def _advance(request: Request, conn, run, user) -> tuple[int, str]:
    """(status, words) of the run, queueing the batch prediction once the training is done."""
    if run.train_job_id is None:
        if run.sent:  # the files are being read and the training is being queued
            return 202, "running: receiving the files\n"
        return 409, "nothing has been sent to this URL yet\n"
    training = store.get_job(conn, run.train_job_id)
    if training.status not in store.TERMINAL:
        run_tokens.extend(conn, run.id)
        return 202, "running: training\n"
    if training.status != store.JobStatus.DONE:
        return _failed(request, run, training, "training")
    if run.predict_job_id is None:
        if run_tokens.claim_predict(conn, run.id):
            args = {
                "project_id": run.project_id,
                "model_id": training.result["model_id"],
                "dataset_id": run.report["predict_dataset_id"],
            }
            if run.report["id_columns"]:
                args["include_columns"] = run.report["id_columns"]
            try:
                ctx = _context(request, conn, run, user)
                job = call_tool("start_batch_predict", args, ctx, actions=True)
                run_tokens.predicting(conn, run.id, job["job_id"])
                history.note_change(request)  # a poll that queues is a change
            except BaseException as e:
                run_tokens.release_predict(conn, run.id)
                if isinstance(e, ToolError):
                    return 422, f"the prediction was refused: {e}\n"
                raise
        return 202, "running: predicting\n"
    prediction = store.get_job(conn, run.predict_job_id)
    if prediction.status not in store.TERMINAL:
        run_tokens.extend(conn, run.id)
        return 202, "running: predicting\n"
    if prediction.status != store.JobStatus.DONE:
        return _failed(request, run, prediction, "prediction")
    return 200, _summary(conn, run, training, prediction)


def _named(names: list[str]) -> str:
    shown = ", ".join(clean_text(n) for n in names[:_SHOWN_COLUMNS])
    more = len(names) - _SHOWN_COLUMNS
    return f"{shown} and {more} more" if more > 0 else shown


def _without_advice(message: str) -> str:
    """``message`` without the shift warning's advice to leave a column out."""
    return message.replace(f" {SHIFT_ADVICE}. ", " ").replace(f" {SHIFT_ADVICE}", "")


def _quoted(names: list[str]) -> str:
    return ", ".join(f"'{clean_text(n)}'" for n in names[:_SHOWN_COLUMNS])


def _class_columns(columns: list[str]) -> list[str]:
    """The probability columns of the classes: ``p_<class>`` right after ``predict``."""
    found = []
    for name in columns[1:]:
        if not name.startswith("p_"):
            break
        found.append(name)
    return found


def _positive_class(positive: str, classes: list[str], metrics: dict, by_class: dict) -> str | None:
    """The line about the class the goal asks for: its AUC against the others and the column of
    its probability (None when the target has no such value)."""
    column = clean_text(f"p_{positive}")
    if column not in classes:
        return None
    auc = by_class.get(classes.index(column))
    if auc is None and len(classes) == 2:
        auc = metrics.get("auc")  # of two classes: the same either way
    said = "" if auc is None else f": AUC {auc:.4f} against the others,"
    return f"positive class '{column[2:]}'{said} probability in column {column}"


def _summary(conn, run, training, prediction) -> str:
    result, report = training.result, run.report
    dataset = projects.get_dataset(conn, prediction.result["dataset_id"])
    metric = str(training.payload["config"].get("sort_metric") or "").lower()
    metrics = {
        k: v
        for k, v in (result.get("metrics") or {}).items()
        if isinstance(v, int | float) and not isinstance(v, bool)
    }
    by_class = {int(m.group(1)): v for k, v in metrics.items() if (m := _CLASS_AUC.fullmatch(k))}
    metrics = {k: v for k, v in metrics.items() if not _CLASS_AUC.fullmatch(k)}
    ordered = sorted(metrics, key=lambda k: k.lower() != metric)[:_SHOWN_METRICS]
    lines = [
        "done",
        f"project {run.project_id}, model {result['model_id']}: {result.get('best_model')} "
        f"(training stopped: {result.get('stop_reason')})",
        "validation on the training data: "
        + ", ".join(f"{name} {metrics[name]:.4f}" for name in ordered),
        f"columns used ({len(report['used'])}): {_named(report['used'])}",
    ]
    columns = [clean_text(n) for n, _ in dataset.schema]
    classes = _class_columns(columns)
    if by_class:  # a target of several values: the AUC of each class against the others
        each = ", ".join(
            f"'{classes[k][2:]}' ({classes[k]}) {v:.4f}"
            for k, v in by_class.items()
            if k < len(classes)
        )
        lines.insert(3, f"auc of each class against the others: {each}")
    positive = run.spec.get("positive_class") or None  # an empty one is none
    asked_class = (
        None if positive is None else _positive_class(positive, classes, metrics, by_class)
    )
    if asked_class is not None:
        lines.insert(3, asked_class)
    if report["left_out"]:
        left = [f"{clean_text(n)} ({r})" for n, r in report["left_out"].items()]
        lines.append("left out: " + "; ".join(left[:_SHOWN_COLUMNS]))
    if report.get("time_column"):
        lines.append(
            "validation: later rows after earlier ones "
            f"(time column '{clean_text(report['time_column'])}')"
        )
    lines += [f"note: {clean_text(n, _WARNING_CHARS)}" for n in report.get("notes", [])]
    if positive is not None and asked_class is None:
        said = f"positive_class '{clean_text(positive)}' is not a value of the target"
        if classes:
            said += f"; the probabilities are in {', '.join(classes)}"
        else:
            said = f"positive_class '{clean_text(positive)}' does not apply: the target is a number"
        lines.append(f"note: {said}")
    notices = [
        event.data.get("message")
        for _, event in store.events_since(conn, prediction.id)
        if event.type == "notice" and event.data.get("kind") in KNOWN_NOTICES
    ]
    warnings = [*report["warnings"], *filter(None, notices)]
    lines += [f"warning: {clean_text(w, _WARNING_CHARS)}" for w in warnings[:_SHOWN_WARNINGS]]
    lines.append(f"predictions: {dataset.n_rows} rows, columns {', '.join(columns)}")
    lines.append(
        "this run is complete: its warnings say how far the scores hold, and no other run is "
        "needed unless the files, the goal or the training time change"
    )
    return "\n".join(lines) + "\n"


@router.get("/{token}", response_class=PlainTextResponse)
def read_run(token: str, request: Request, conn: Conn):
    run, user = _access(request, conn, token)
    status, words = _advance(request, conn, run, user)
    return PlainTextResponse(words, status_code=status)


@router.get("/{token}/predictions.csv")
def read_predictions(token: str, request: Request, conn: Conn):
    run, user = _access(request, conn, token)
    status, words = _advance(request, conn, run, user)
    if status != 200:
        return PlainTextResponse(words, status_code=status)
    result = store.get_job(conn, run_tokens.find(conn, token).predict_job_id).result
    dataset = projects.get_dataset(conn, result["dataset_id"])
    return attachment(
        export_csv(request.app.state.storage, dataset),
        "text/csv; charset=utf-8",
        content_disposition("predictions"),
    )
