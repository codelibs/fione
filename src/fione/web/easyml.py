"""The EasyML wizard: project dashboard, upload of training data, data analysis, run, live
progress, prediction summary and new predictions.

Pages use the same services as the API, with its authorization: every id in a path is
resolved and must belong to the path's project (404 otherwise, as for a project the user
cannot read); writes need write access (403 for a viewer). Writes are form posts carrying
the session's CSRF token in ``csrf_token``. Uploads check the session, write access and
``Origin`` before the body is read, and the token right after the form is parsed.
"""

import logging
import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlencode

import numpy as np
import pyarrow as pa
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException

from fione import i18n
from fione.api.deps import Conn
from fione.api.routes_datasets import cell
from fione.api.routes_jobs import cancel
from fione.api.routes_models import serving_bundle_of
from fione.api.schemas import MAX_ID, event_out, job_out
from fione.auth.roles import ProjectAccess, Role
from fione.data.profile import LEAK_STRONG, SCORE_REASONS, LeakCheck, leak_code
from fione.engine import explain
from fione.engine import metrics as engine_metrics
from fione.engine.artifact import (
    MODEL_FILE,
    IncompatibleModelError,
    UntrustedArtifactError,
    read_manifest,
)
from fione.engine.automl import MEDIAN_ORDER
from fione.engine.config import TargetError, TrainConfig
from fione.engine.prep import validate_target
from fione.jobs import store
from fione.jobs.store import TERMINAL, Job, JobStatus
from fione.models import explanations
from fione.models import service as models
from fione.models.bundle import BundleError
from fione.models.explanations import model_columns
from fione.models.live import Busy, TooLarge, Untrusted
from fione.models.rating import Baseline, Rating, star_rating, target_baseline
from fione.models.service import ModelNotFound, ModelRecord
from fione.modules.registry import redact
from fione.predict.batch import (
    PREDICT,
    ROW_NOTICES,
    SHOWN_COLUMNS,
    check_inputs,
    number_text,
)
from fione.projects import databases
from fione.projects import service as projects
from fione.projects.ingest import (
    read_dataset,
    read_dataset_rows,
    read_dataset_sample,
    skipped_documents,
)
from fione.projects.service import Dataset, DatasetNotFound, DatasetType
from fione.schema import clean_text
from fione.tools.builtin import (
    _COMPUTED_TARGETS,
    _LINK_DATASETS,
    RARE_CLASS_SHARE,
    class_count,
    is_skewed_target,
    ordered_classes,
    propose,
    rare_class_share,
    recommended_metric,
    repeated_id_choice,
    repeated_values_in_test,
    runtime_need_secs,
    sample_profile,
)
from fione.web.access import Ctx
from fione.web.access import action as _action
from fione.web.access import dataset_in as _dataset
from fione.web.access import job_in as _job
from fione.web.access import model_in as _model
from fione.web.access import page as _page
from fione.web.uploads import UploadProblem as _UploadProblem
from fione.web.uploads import receive_csv as _receive_csv
from fione.web.uploads import upload_context as _upload_context
from fione.web.views import UiError, language, render
from fione.web.views import size_text as _size

log = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

# Merged into every training config the wizard submits (tests make runs fast with it).
EASYML_CONFIG: dict = {}
RUNTIME_PRESETS = (1, 3, 10, 30, 60, 120)  # minutes
DEFAULT_RUNTIME = 3
MAX_RUNTIME_DIGITS = 6  # custom minutes: a whole number of 1 or more, at most 6 digits
TASKS = ("classification", "regression")
PREVIEW_ROWS = 10
RESULT_PREVIEW_ROWS = 20
RESULT_CONTRIB_COLUMNS = 20  # contribution columns previewed (all are in the download)
WHY_ROWS = 5  # rows of the prediction result explained
WHY_TOP = 5  # columns shown per row; the rest are summed as "other columns"
# The reasons load only when asked for (a button) for a model whose 5 rows would take more
# than a tenth of the explanation cell cap: costly to compute while the page opens.
WHY_HEAVY = 10
RECENT_JOBS = 10
TOP_INPUTS = 5
EVENT_DETAILS = 20
# The analysis profiles a sample of the rows of every column: about PROFILE_CELLS cells, between
# PROFILE_MIN_ROWS and PROFILE_MAX_ROWS rows (fewer rows for wider data).
PROFILE_CELLS = 2_000_000
PROFILE_MAX_ROWS = 50_000
PROFILE_MIN_ROWS = 500
# Form fields a run or prediction post may have (one per checked column); the body itself
# stays under the 1 MiB limit of non-upload requests.
MAX_FORM_FIELDS = 20_000
STOP_POLLING = 286  # the HTMX status that ends hx-trigger polling


def _admin(ctx: Ctx) -> bool:
    return ctx.auth.user.role == Role.ADMIN


def _storage(request: Request):
    return request.app.state.storage


def _names(dataset: Dataset) -> list[str]:
    return [name for name, _ in dataset.schema]


def _baseline(request: Request, conn, record: ModelRecord) -> Baseline:
    """The rating baseline of a model's training target: read from the whole column once,
    then cached (datasets never change)."""
    key = (record.project_id, record.dataset_id, record.target, record.task)
    return request.app.state.ui_baselines.get(
        key, lambda: target_baseline(_storage(request), conn, *key)
    )


def _ratings(request: Request, conn, records: list[ModelRecord]) -> dict[int, Rating]:
    out = {}
    for record in records:
        baseline = _baseline(request, conn, record)
        out[record.id] = star_rating(
            record.task,
            record.metrics,
            majority_rate=baseline.majority_rate,
            target_std=baseline.target_std,
            degraded=record.stop_reason == "error",
        )
    return out


def _view(request: Request, template: str, ctx: Ctx, *, status: int = 200, **context) -> Response:
    return render(request, template, ctx.auth, status=status, ctx=ctx, nav="projects", **context)


# --- project dashboard --------------------------------------------------------------------


@router.get("/projects/{pid}")
def dashboard(request: Request, conn: Conn, pid: str) -> Response:
    ctx = _page(request, conn, pid)
    datasets = projects.list_datasets(conn, pid)[::-1]  # newest first
    records = models.list_models(conn, pid)
    ratings = _ratings(request, conn, records)
    ranked = sorted(records, key=lambda r: (-ratings[r.id].stars, -r.created_at, -r.id))
    # Each training queues an explain job: listed with the jobs, not among the recent runs.
    jobs = store.list_jobs(conn, pid, limit=RECENT_JOBS, exclude_kinds=("explain",))
    training = next((j for j in jobs if j.kind == "automl" and j.status not in TERMINAL), None)
    train_sets = [d for d in datasets if d.type == DatasetType.TRAIN]
    members = projects.list_members(conn, pid) if ctx.access == ProjectAccess.OWNER else None
    return _view(
        request,
        "project.html",
        ctx,
        datasets=datasets,
        models=ranked,
        ratings=ratings,
        jobs=jobs,
        training=training,
        latest_train=train_sets[0] if train_sets else None,
        members=members,
        join_targets=join_targets(datasets),
    )


# --- uploads ------------------------------------------------------------------------------


def _upload_view(request: Request, conn, ctx: Ctx, *, status: int = 200, problem=None) -> Response:
    return _view(
        request,
        "upload.html",
        ctx,
        status=status,
        limit=_size(request.app.state.settings.max_upload_bytes),
        connections=databases.names(conn, request.app.state.settings, ctx.project.id),
        problem=problem,
    )


@router.get("/projects/{pid}/upload")
def upload_page(request: Request, conn: Conn, pid: str) -> Response:
    return _upload_view(request, conn, _page(request, conn, pid, "write"))


@router.post("/projects/{pid}/upload")
async def upload(request: Request, conn: Conn, pid: str) -> Response:
    ctx = await _upload_context(request, conn, pid)
    try:
        made = await _receive_csv(request, conn, ctx, DatasetType.TRAIN, after={"then": "analyze"})
    except _UploadProblem as problem:
        return _upload_view(request, conn, ctx, status=problem.status, problem=problem)
    if isinstance(made, Job):  # a ZIP of images
        return RedirectResponse(f"/projects/{pid}/jobs/{made.id}", 303)
    return RedirectResponse(f"/projects/{pid}/datasets/{made.id}/analyze", 303)


# --- data analysis and run ----------------------------------------------------------------


@dataclass
class RunForm:
    """What the analysis form holds: the defaults, or what the user posted."""

    target: str
    inputs: set[str]
    task: str
    runtime: str  # a preset (minutes) or "custom"
    custom: str = ""


def join_targets(datasets: list[Dataset]) -> list[tuple[str, list[str]]]:
    """The columns a join can be proposed for, by train dataset (name, columns), among the
    datasets the link search reads (the oldest ``_LINK_DATASETS``): none unless two of them are
    train datasets (another table is uploaded as one; the test data and the predictions of one
    table are not tables to join)."""
    examined = sorted(datasets, key=lambda d: d.id)[:_LINK_DATASETS]
    trains = [d for d in examined if d.type == DatasetType.TRAIN]
    return [(d.name, _names(d)) for d in trains] if len(trains) >= 2 else []


def _default_target(names: list[str], kinds: dict[str, str]) -> str:
    """The last column, unless it looks like an id or holds one value: then the last that
    does not. Of a ZIP of images, whose last columns are features, the folder."""
    usable = [n for n in names if kinds.get(n) not in ("id", "constant")]
    if names[:3] == ["path", "folder", "image_000"] and "folder" in usable:
        return "folder"
    return usable[-1] if usable else names[-1]


def _profile_rows(dataset: Dataset) -> int:
    """How many rows the analysis profiles: fewer for wide data, so a profile costs
    about ``PROFILE_CELLS`` cells whatever the shape."""
    rows = PROFILE_CELLS // max(1, dataset.n_cols)
    return max(PROFILE_MIN_ROWS, min(PROFILE_MAX_ROWS, rows))


def _profile(request: Request, dataset: Dataset):
    """The dataset's target-independent column profile, computed once and cached."""
    rows = _profile_rows(dataset)
    return request.app.state.ui_profiles.get(
        dataset.id, lambda: sample_profile(_storage(request), dataset, _names(dataset), rows)
    )


def _chosen(request: Request, dataset: Dataset, target: str | None) -> str:
    """``target`` if it is a column of ``dataset``, else the default target."""
    names = _names(dataset)
    if target in names:
        return target
    return _default_target(names, {c.name: c.kind for c in _profile(request, dataset).columns})


def _leak_check(request: Request, dataset: Dataset, target: str):
    """``(proposal or None, (LeakCheck, task))`` for a column ``target`` of ``dataset``.

    The leak check and the task are cached per dataset and target; the proposal is returned
    only when it had to be made for them. A partial check (its time budget ran out) is not
    kept, so the next request checks again."""
    made = []

    def compute():
        found = propose(
            _storage(request),
            dataset,
            target,
            _names(dataset),
            _profile_rows(dataset),
            profile=_profile(request, dataset),
        )
        made.append(found)
        check = LeakCheck(
            found.profile.leak_suspects,
            found.profile.leak_partial,
            found.profile.derived,
            found.profile.derived_cut,
            found.profile.paired,
            found.profile.paired_cut,
            found.profile.products,
            found.profile.products_cut,
        )
        return check, found.task

    entry = request.app.state.ui_leaks.get(
        (dataset.id, target),
        compute,
        keep=lambda e: (
            not (e[0].partial or e[0].derived_cut or e[0].paired_cut or e[0].products_cut)
        ),
    )
    return (made[0] if made else None), entry


def recommended_runtime(dataset: Dataset, profile=None, classes: int = 2) -> int:
    """The smallest preset (minutes) that covers ``runtime_need_secs``, from the default up."""
    need = runtime_need_secs(dataset, profile, classes) / 60
    return next(
        (m for m in RUNTIME_PRESETS if m >= DEFAULT_RUNTIME and m >= need), RUNTIME_PRESETS[-1]
    )


def _analysis(request: Request, conn, ctx: Ctx, dataset: Dataset, target: str | None):
    """The analysis of ``dataset`` for ``target`` (or the default one) and the defaults."""
    names = _names(dataset)
    profile = _profile(request, dataset)
    chosen = _chosen(request, dataset, target)
    found, (check, task) = _leak_check(request, dataset, chosen)
    if found is None:  # from the cache: only the target column is read
        found = propose(
            _storage(request),
            dataset,
            chosen,
            names,
            _profile_rows(dataset),
            profile=profile,
            check=check,
            task=task,
        )
    reasons = {col.name: col.kind for col in found.ignore}  # id, constant: unchecked
    warnings = {}  # score-based leak suspects: they stay checked
    # A forecast_rows table holds only what was known before the date of each row: a value
    # that repeats the target's there (the season's) is no leak, so none is unchecked. Except the
    # columns its "known" names: that they are settled beforehand is the user's word only.
    made = store.module_job_of(conn, dataset.id, "forecast_rows")
    forecast = made is not None and made.payload["params"]["target"] == chosen
    named = made.payload["params"].get("known", []) if forecast else []
    for suspect in found.profile.leak_suspects:
        key = leak_code(suspect.reason)  # reasons in SCORE_REASONS only warn
        if suspect.reason in SCORE_REASONS:
            warnings[suspect.column] = (key, suspect.score)
        elif not forecast or suspect.column in named:
            reasons.setdefault(suspect.column, key)
    columns = []
    for i, col in enumerate(found.profile.columns, start=1):
        warning, score = warnings.get(col.name, (None, None))
        columns.append(
            {
                "index": i,
                "profile": col,
                "reason": reasons.get(col.name),
                "warning": warning,
                "score": score,
                "target": col.name == chosen,
            }
        )
    defaults = RunForm(
        target=chosen,
        inputs={n for n in names if n != chosen and n not in reasons},
        task=found.task,
        runtime=str(recommended_runtime(dataset, found.profile, class_count(found.y, found.task))),
    )
    return found, columns, defaults


def _warnings(dataset: Dataset, found, task: str, inputs: set[str]) -> list[tuple[str, str, dict]]:
    """``(level, key, vars)`` for what training will refuse or should be checked, the leak
    notes counted over the checked ``inputs``. The whole target column goes through the
    engine's own check, as ``submit_training`` does."""
    out = []
    if dataset.type != DatasetType.TRAIN:
        out.append(("danger", "analysis.warn.not_train", {}))
    if dataset.n_cols < 2:
        out.append(("danger", "analysis.warn.one_column", {}))
    try:
        validate_target(found.y, task, TrainConfig.nfolds)
    except TargetError as e:
        out.append(("danger", f"analysis.target_error.{e.code}", e.details))
    if found.target.kind == "id":
        out.append(("warning", "analysis.warn.target_id", {}))
    suspects = found.profile.leak_suspects
    exact = [s for s in suspects if s.reason not in SCORE_REASONS and s.column not in inputs]
    if exact:
        out.append(("info", "analysis.warn.leaks", {"n": len(exact)}))
    # by default every score suspect is checked, except an id or constant column
    scored = [s for s in suspects if s.reason in SCORE_REASONS and s.column in inputs]
    if scored:
        level = "warning" if max(s.score for s in scored) >= LEAK_STRONG else "info"
        out.append((level, "analysis.warn.leak_scores", {"n": len(scored)}))
    derived = found.profile.derived
    if derived is not None and {derived.column, *derived.keys} & inputs:
        params = {"column": derived.column, "first": derived.keys[0]}
        if len(derived.keys) > 1:
            params["second"] = derived.keys[1]
        code = "leak_derived" if len(derived.keys) == 1 else "leak_derived_pair"
        out.append(("warning", f"analysis.warn.{code}", params))
    paired = found.profile.paired
    if paired is not None and {paired.first, paired.second} & inputs:
        out.append(
            ("warning", "analysis.warn.leak_pair", {"first": paired.first, "second": paired.second})
        )
    for product in found.profile.products:
        if {product.first, product.second} <= inputs:
            code = _COMPUTED_TARGETS[product.op][0]
            params = {"first": product.first, "second": product.second}
            out.append(("warning", f"analysis.warn.{code}", params))
    if found.profile.leak_partial:
        out.append(("info", "analysis.warn.leak_partial", {}))
    classes = class_count(found.y, task)
    minutes = recommended_runtime(dataset, found.profile, classes)
    if minutes > DEFAULT_RUNTIME:
        out.append(
            (
                "info",
                "analysis.tip.runtime",
                {"rows": f"{dataset.n_rows:,}", "cols": dataset.n_cols, "minutes": minutes},
            )
        )
    if runtime_need_secs(dataset, found.profile, classes) > RUNTIME_PRESETS[-1] * 60:
        out.append(("info", "analysis.tip.runtime_long", {"minutes": RUNTIME_PRESETS[-1]}))
    return out


def _tips(request: Request, conn, dataset: Dataset, found, task: str) -> list[tuple[str, dict]]:
    """``(key, vars)`` for advanced settings that suit the data: a skewed non-negative number
    to predict (``target_transform``), ordered classes (``sort_metric``), a rare class
    (``decision``) and an ID column that repeats over rows (``cv_group_column``), unless the test
    data holds its values too."""
    tips = []
    if is_skewed_target(found.y, task):
        tips.append(("analysis.tip.skewed_target", {}))
    elif (share := rare_class_share(found.y, task)) is not None:
        tips.append(("analysis.tip.rare_class", {"share": _pct(share)}))
    if (ordered := ordered_classes(found.y, task)) is not None:
        tips.append(("analysis.tip.ordered_classes", {"low": ordered[0], "high": ordered[1]}))
    if (
        repeated := repeated_id_choice(
            _storage(request),
            conn,
            dataset,
            found.profile,
            found.target.name,
            _profile_rows(dataset),
        )
    ) is not None:
        shared = repeated_values_in_test(
            _storage(request), conn, dataset, repeated.name, _profile_rows(dataset)
        )
        key = "analysis.tip.repeated_id_in_test" if shared else "analysis.tip.repeated_id"
        tips.append((key, {"column": repeated.name}))
    return tips


def _pct(rate: float) -> str:
    """A rate as a percentage for people: ``0``, ``<0.1``, ``2.5`` or ``40``."""
    if rate <= 0:
        return "0"
    if rate < 0.001:
        return "<0.1"
    value = rate * 100
    return f"{value:.1f}".removesuffix(".0") if value < 10 else f"{value:.0f}"


def _preview(request: Request, dataset: Dataset, rows: int, columns=None) -> dict:
    frame = read_dataset_sample(_storage(request), dataset, max_rows=rows, columns=columns)
    cells = [
        [cell(v) for v in row] for row in frame.astype(object).itertuples(index=False, name=None)
    ]
    numeric = [  # right-aligned columns: numbers only (gaps aside)
        all(
            isinstance(r[i], int | float) and not isinstance(r[i], bool)
            for r in cells
            if r[i] is not None
        )
        for i in range(frame.shape[1])
    ]
    return {"columns": list(frame.columns), "rows": cells, "numeric": numeric}


def _analysis_view(
    request: Request,
    conn,
    ctx: Ctx,
    dataset: Dataset,
    target: str | None,
    *,
    posted: RunForm | None = None,
    errors: dict | None = None,
    detail: str | None = None,
    status: int = 200,
) -> Response:
    found, columns, defaults = _analysis(request, conn, ctx, dataset, target)
    form = posted if posted is not None and posted.target == defaults.target else defaults
    missing = [col.missing_rate for col in found.profile.columns]
    # The language switch comes back here (never to the run form's POST-only path).
    here = f"/projects/{ctx.project.id}/datasets/{dataset.id}/analyze?"
    here += urlencode({"target": defaults.target})
    return _view(
        request,
        "analysis.html",
        ctx,
        status=status,
        here=here,
        dataset=dataset,
        skipped=skipped_documents(_storage(request), dataset),
        found=found,
        columns=columns,
        form=form,
        detected=defaults.task,
        warnings=_warnings(dataset, found, form.task, form.inputs),
        tips=_tips(request, conn, dataset, found, form.task),
        target_missing=float(found.y.isna().mean()) if len(found.y) else 0.0,
        target_values=int(found.y.nunique()),
        missing_pct=_pct(sum(missing) / len(missing)) if missing else "0",
        pct=_pct,
        sample_rows=found.profile.n_rows,  # the rows profiled: a sample
        preview=_preview(request, dataset, PREVIEW_ROWS),
        presets=RUNTIME_PRESETS,
        n_inputs=len(form.inputs),
        errors=errors or {},
        detail=detail,
    )


@router.get("/projects/{pid}/datasets/{did}/analyze")
def analyze(request: Request, conn: Conn, pid: str, did: str, target: str | None = None):
    ctx = _page(request, conn, pid)
    return _analysis_view(request, conn, ctx, _dataset(conn, ctx, did), target)


def _minutes(runtime: str, custom: str) -> int | None:
    if runtime == "custom":
        text = custom.strip()
        ok = text.isascii() and text.isdigit() and len(text) <= MAX_RUNTIME_DIGITS
        return int(text) if ok and int(text) >= 1 else None
    return int(runtime) if runtime in {str(m) for m in RUNTIME_PRESETS} else None


async def _posted(request: Request) -> FormData | None:
    """The posted form, with room for one field per column; None if it has more. A form
    that cannot be read at all is a 400 page."""
    try:
        return await request.form(max_fields=MAX_FORM_FIELDS)
    except StarletteHTTPException as e:
        if e.status_code != 400:
            raise
        if str(e.detail).startswith("Too many fields"):  # Starlette's MultiPartException
            return None
        raise UiError(400, "error.form") from None


Posted = Annotated[FormData | None, Depends(_posted)]


def _text(form: FormData, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def _texts(form: FormData, name: str) -> list[str]:
    return [v for v in form.getlist(name) if isinstance(v, str)]


@router.post("/projects/{pid}/datasets/{did}/run")
def run(request: Request, conn: Conn, pid: str, did: str, form: Posted) -> Response:
    """Queue training from the analysis form; anything wrong goes back to the form, inline,
    with nothing queued."""
    if form is None:  # nothing is changed: shown to whoever may write here
        ctx = _page(request, conn, pid, "write")
        errors = {"form": "analysis.error.too_many_fields"}
        dataset = _dataset(conn, ctx, did)
        return _analysis_view(request, conn, ctx, dataset, None, errors=errors, status=422)
    ctx = _action(request, conn, pid, _text(form, "csrf_token"))
    dataset = _dataset(conn, ctx, did)
    names = _names(dataset)
    target, task = _text(form, "target"), _text(form, "task")
    runtime, runtime_custom = _text(form, "runtime"), _text(form, "runtime_custom")
    chosen = {c for c in _texts(form, "inputs") if c != target}
    posted = RunForm(target, chosen, task, runtime, runtime_custom)
    errors = {}
    if target not in names:
        errors["target"] = "analysis.error.target"
    if not chosen <= set(names):
        errors["inputs"] = "analysis.error.inputs_unknown"
    elif not chosen:
        errors["inputs"] = "analysis.error.inputs_empty"
    if task not in TASKS:
        errors["task"] = "analysis.error.task"
    minutes = _minutes(runtime, runtime_custom)
    if minutes is None:
        errors["runtime"] = "analysis.error.runtime"
    if errors:
        return _analysis_view(
            request, conn, ctx, dataset, target, posted=posted, errors=errors, status=422
        )
    config = {
        "target": target,
        "task": task,
        "max_runtime_secs": minutes * 60,
        "ignored_columns": [n for n in names if n != target and n not in chosen],
        **EASYML_CONFIG,
    }
    errors, detail = {}, None
    try:
        try:
            y = read_dataset(_storage(request), dataset, [target])[target]
        except KeyError:  # its data is gone from storage
            raise DatasetNotFound(dataset.id) from None
        config["sort_metric"] = recommended_metric(y, task)
        job = models.submit_training(
            conn, _storage(request), ctx.auth.user, pid, dataset.id, config
        )
    except TargetError:  # the warning above the columns says why, in the user's language
        errors = {"target": "analysis.error.target_data"}
    except DatasetNotFound:  # its data is gone from storage
        raise UiError(404, "error.not_found") from None
    except (ValueError, PermissionError) as e:  # ConfigError is a ValueError
        errors, detail = {"form": "analysis.error.config"}, redact(str(e))
    if errors:
        return _analysis_view(
            request,
            conn,
            ctx,
            dataset,
            target,
            posted=posted,
            errors=errors,
            detail=detail,
            status=422,
        )
    return RedirectResponse(f"/projects/{pid}/jobs/{job.id}", 303)


# --- job progress -------------------------------------------------------------------------


def _clock(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def _share(value) -> float:
    """A stored importance share as a float: 0.0 when missing, not a finite number, or too
    large to show in percent (a hand-made record)."""
    number = finite(value)
    return number if number is not None and math.isfinite(number * 100) else 0.0


def contribution_shares(payload: dict) -> tuple[list[tuple[str, float]], bool]:
    """A stored explanation's importance as ``(column, share)`` by share, and whether an
    entry could not be read (and was left out). The payload is untrusted and may have been
    trimmed: the shares need not add up to 1. A column listed again is left out."""
    entries = payload.get("importance")
    if not isinstance(entries, list):
        return [], entries is not None
    shares, seen, partial = [], set(), False
    for entry in entries:
        share = finite(entry.get("share")) if isinstance(entry, dict) else None
        if share is None or not 0 <= share <= 1 or not isinstance(entry.get("column"), str):
            partial = True
            continue
        if entry["column"] not in seen:
            seen.add(entry["column"])
            shares.append((entry["column"], share))
    shares.sort(key=lambda kv: -kv[1])
    return shares, partial


def finite(value) -> float | None:
    """A stored number as a float; None when it is not a finite number within float range."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:  # an int beyond the float range
        return None


def _number(value) -> str:
    """A metric for people: three significant digits, thousands separated."""
    try:
        if value is None or not math.isfinite(value):
            return "—"
    except OverflowError:  # an int beyond the float range (a hand-made record)
        return "—"
    return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:.3g}"


def _stage(job: Job, events: list) -> tuple[str, dict]:
    """The i18n key and variables of what the job is doing now, from its events."""
    if job.status in TERMINAL:
        return f"job.stage.{job.status.value}", {}
    if job.status == JobStatus.QUEUED:
        return "job.stage.queued", {}
    last = events[-1][1] if events else None
    if job.kind in ("export_models", "module", databases.JOB_KIND):
        return f"job.stage.{job.kind}", {}
    if job.kind == "images":
        data = {} if last is None else last.data
        done, total = data.get("images_done"), data.get("images_total")
        if type(done) is int and type(total) is int:
            return "job.stage.images", {"done": f"{done:,}", "total": f"{total:,}"}
        return "job.stage.reading", {}
    if job.kind == "batch_predict":
        if last is None or last.type == "started":
            return "job.stage.reading", {}
        if last.type == "finished":
            return "job.stage.saving", {}
        done, total = last.data.get("rows_done"), last.data.get("rows_total")
        if isinstance(done, int) and isinstance(total, int):
            return "job.stage.predicting", {"done": f"{done:,}", "total": f"{total:,}"}
        return "job.stage.reading", {}
    if job.kind == "explain":
        if last is None:
            return "job.stage.reading", {}
        if last.type == "finished":
            return "job.stage.saving", {}
        done, total = last.data.get("columns_done"), last.data.get("columns_total")
        if type(done) is int and type(total) is int and 0 <= done <= total:
            return "job.stage.explaining", {"done": f"{done:,}", "total": f"{total:,}"}
        return "job.stage.importance", {}
    if last is None or last.type == "started":
        return "job.stage.preparing", {}
    if last.type in ("ensemble", "stopped") and "family" not in last.data:
        return "job.stage.ensemble", {}
    if last.type == "finished":
        return "job.stage.saving", {}
    family = next(
        (e.data["family"] for _, e in reversed(events) if isinstance(e.data.get("family"), str)),
        None,
    )
    return ("job.stage.trying", {"family": family}) if family else ("job.stage.preparing", {})


def _job_view(request: Request, conn, ctx: Ctx, job: Job) -> dict:
    events = store.events_since(conn, job.id)
    admin = _admin(ctx)
    now = time.time()
    started, finished = job.started_at, job.finished_at
    elapsed = None if started is None else (finished or now) - started
    pid = ctx.project.id
    budget = progress = None
    trials = [e for _, e in events if e.type == "trial"]
    # (the median variants score a pinball loss: not on the scale of the others)
    scores = [e.data.get("best_so_far") for e in trials if e.data.get("family") not in MEDIAN_ORDER]
    scores = [s for s in scores if isinstance(s, int | float) and math.isfinite(s)]
    next_url = back_url = None
    if job.kind == "automl":
        config = job.payload.get("config") or {}
        budget = config.get("max_runtime_secs")
        if isinstance(budget, int) and budget > 0 and elapsed is not None:
            progress = min(1.0, elapsed / budget)
        if job.status == JobStatus.DONE and (job.result or {}).get("model_id"):
            next_url = f"/projects/{pid}/models/{job.result['model_id']}/summary"
        dataset_id, target = job.payload.get("dataset_id"), config.get("target")
        if dataset_id:
            query = urlencode({"target": target}) if isinstance(target, str) else ""
            back_url = f"/projects/{pid}/datasets/{dataset_id}/analyze" + (
                f"?{query}" if query else ""
            )
    elif job.kind == "batch_predict":
        rows = [e.data for _, e in events if isinstance(e.data.get("rows_total"), int)]
        if rows and rows[-1]["rows_total"] > 0:
            progress = min(1.0, rows[-1].get("rows_done", 0) / rows[-1]["rows_total"])
        if job.status == JobStatus.DONE:
            next_url = f"/projects/{pid}/jobs/{job.id}/result"
        if job.payload.get("model_id"):
            back_url = f"/projects/{pid}/models/{job.payload['model_id']}/predict"
    elif job.kind == "images":
        read = [e.data for _, e in events if type(e.data.get("images_total")) is int]
        if read and read[-1]["images_total"] > 0:
            progress = min(1.0, read[-1].get("images_done", 0) / read[-1]["images_total"])
        then, model_id = job.payload.get("then"), job.payload.get("model_id")
        back_url = f"/projects/{pid}/datasets"
        if then == "analyze":
            back_url = f"/projects/{pid}/upload"
        elif then == "predict" and isinstance(model_id, int):
            back_url = f"/projects/{pid}/models/{model_id}/predict"
        dataset_id = (job.result or {}).get("dataset_id")
        if job.status == JobStatus.DONE and isinstance(dataset_id, int):
            next_url = f"/projects/{pid}/datasets/{dataset_id}"
            if then == "analyze":
                next_url += "/analyze"
            elif then == "predict" and isinstance(model_id, int):
                next_url = f"{back_url}?dataset={dataset_id}"
    elif job.kind == "explain" and isinstance(job.payload.get("model_id"), int):
        # Both ways lead to the model's Explain tab (it says what a failure left there).
        back_url = f"/projects/{pid}/models/{job.payload['model_id']}?tab=explain"
        if job.status == JobStatus.DONE:
            next_url = back_url
    elif job.kind == "export_models" and job.status == JobStatus.DONE:
        next_url = f"/projects/{pid}/models#export"  # the download is offered there
    elif job.kind == "module":
        dataset_id, module_id = job.payload.get("dataset_id"), job.payload.get("module_id")
        if ctx.can_write and isinstance(dataset_id, int) and isinstance(module_id, str):
            # the form it was run from, filled in as it was
            back_url = f"/projects/{pid}/datasets/{dataset_id}/modules/{module_id}?job={job.id}"
        if job.status == JobStatus.DONE:
            # the result is a new dataset: its rows
            made = (job.result or {}).get("dataset_id")
            next_url = f"/projects/{pid}/datasets"
            if isinstance(made, int):
                next_url += f"/{made}?tab=data"
    elif job.kind == databases.JOB_KIND:
        back_url = f"/projects/{pid}/datasets?import=database"
        if job.status == JobStatus.DONE and (job.result or {}).get("dataset_id"):
            next_url = f"/projects/{pid}/datasets/{job.result['dataset_id']}"
            if job.payload.get("type") == DatasetType.TRAIN and ctx.can_write:  # as an upload
                next_url += "/analyze"
    if job.status == JobStatus.DONE:
        progress = 1.0
    stage, stage_vars = _stage(job, events)
    details = []
    for event_id, event in events:
        if event.type in ("notice", "error"):
            data = event_out(event_id, event, admin=admin)["data"]
            text = data.get("message") or data.get("error")
            if isinstance(text, str) and text:
                details.append((event.ts, text))
    return {
        "job": job,
        "info": job_out(job, admin=admin),  # the message as the API shows it to this user
        "terminal": job.status in TERMINAL,
        "stage": stage,
        "stage_vars": stage_vars,
        "elapsed": _clock(elapsed),
        "budget": _clock(budget) if isinstance(budget, int) else None,
        "remaining": _clock(budget - elapsed) if progress is not None and budget else None,
        "progress": progress,
        "n_trials": len(trials),
        "best": _number(min(scores)) if scores else None,
        "next_url": next_url,
        "back_url": back_url,
        "details": details[-EVENT_DETAILS:],
    }


@router.get("/projects/{pid}/jobs/{jid}")
def job_page(request: Request, conn: Conn, pid: str, jid: str) -> Response:
    ctx = _page(request, conn, pid)
    job = _job(conn, ctx, jid)
    return _view(request, "job.html", ctx, **_job_view(request, conn, ctx, job))


@router.get("/projects/{pid}/jobs/{jid}/status")
def job_status(request: Request, conn: Conn, pid: str, jid: str) -> Response:
    """The polled fragment. A finished job's has no trigger, so polling stops; a successful
    one sends HTMX on to its result."""
    polling = bool(request.headers.get("hx-request"))
    try:
        ctx = _page(request, conn, pid)
        view = _job_view(request, conn, ctx, _job(conn, ctx, jid))
    except UiError as e:
        if not polling or e.status == 401:  # 401: HTMX is sent to the login page
            raise
        return _polling_stopped(request, e.key, "job.gone_hint")
    except Exception:  # maybe transient (a busy database): reloading may recover
        if not polling:
            raise
        log.exception("the status of job %s could not be shown", jid)
        return _polling_stopped(request, "error.generic", "job.reload_hint")
    response = _view(request, "_job_status.html", ctx, fragment=True, **view)
    if polling and view["job"].status == JobStatus.DONE and view["next_url"]:
        response.headers["HX-Redirect"] = view["next_url"]
    return response


def _polling_stopped(request: Request, key: str, hint: str) -> Response:
    """For the poller, a refusal or failure as a final fragment: HTMX swaps a 286 and stops
    polling (an error status would be left unswapped and polled again forever)."""
    message = i18n.t(key, language(request))
    return render(request, "_job_gone.html", status=STOP_POLLING, message=message, hint=hint)


@router.post("/projects/{pid}/jobs/{jid}/cancel")
def cancel_job(
    request: Request,
    conn: Conn,
    pid: str,
    jid: str,
    csrf_token: Annotated[str, Form()] = "",
    back: Annotated[str, Form()] = "",
) -> Response:
    """Cancel, then back to the job's page, or to the job list when ``back`` is ``list``."""
    ctx = _action(request, conn, pid, csrf_token)
    job = _job(conn, ctx, jid)
    if job.status not in TERMINAL:
        cancel(request, conn, job)
    if back == "list":
        return RedirectResponse(f"/projects/{pid}/jobs", 303)
    return RedirectResponse(f"/projects/{pid}/jobs/{job.id}", 303)


# --- prediction summary -------------------------------------------------------------------


def _unit(value) -> float | None:
    """A stored rate, or None when it is not a number from 0 to 1."""
    ok = isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1
    return value if ok else None


def _rare_class_sentence(diagnostics: dict | None) -> tuple[str, dict] | None:
    """What the model finds of a binary target's rare class (under ``RARE_CLASS_SHARE`` of the
    rows), from the stored per-class diagnostics; None when the classes are not that
    unbalanced or the diagnostics cannot be read."""
    try:
        rows, labels = diagnostics["per_class"], diagnostics["labels"]
        rare = min(rows, key=lambda row: row["support"])
        share = rare["support"] / sum(row["support"] for row in rows)
        index, recall, precision = rare["class"], _unit(rare["recall"]), _unit(rare["precision"])
    except (TypeError, KeyError, ValueError, ZeroDivisionError):
        return None
    if (
        len(rows) != 2
        or not 0 < share < RARE_CLASS_SHARE
        or not isinstance(labels, list)
        or type(index) is not int
        or not 0 <= index < len(labels)
    ):
        return None
    params = {"label": clean_text(labels[index]), "share": _pct(share)}
    if recall == 0:  # the precision is undefined when the model never predicts the class
        return "summary.score.rare_none", params
    if recall is None or precision is None:
        return None
    return "summary.score.rare", params | {"recall": _pct(recall), "precision": _pct(precision)}


def _score_sentence(record: ModelRecord, rating: Rating, baseline) -> tuple[str, dict] | None:
    m = record.metrics
    if record.task == "classification" and (rare := _rare_class_sentence(record.diagnostics)):
        return rare
    if rating.metric == "accuracy" and rating.note != "single_class":
        return "summary.score.accuracy", {
            "pct": f"{m['accuracy'] * 100:.0f}",
            "base": f"{baseline.majority_rate * 100:.0f}",
        }
    if rating.metric == "auc":
        return "summary.score.auc", {"auc": f"{m['auc']:.2f}"}
    if rating.metric == "rmse" and rating.note != "constant_target":
        return "summary.score.rmse", {
            "error": _number(m["rmse"]),
            "spread": _number(baseline.target_std),
        }
    if rating.metric == "r2":
        return "summary.score.r2", {"pct": f"{max(0.0, m['r2']) * 100:.0f}"}
    mae = m.get("mae")
    if record.task == "regression" and isinstance(mae, int | float) and math.isfinite(mae):
        return "summary.score.mae", {"error": _number(mae)}
    return None


@router.get("/projects/{pid}/models/{mid}/summary")
def summary(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = _page(request, conn, pid)
    record = _model(conn, ctx, mid)
    rating = _ratings(request, conn, [record])[record.id]
    baseline = _baseline(request, conn, record)  # cached by _ratings
    elapsed = None
    if record.job_id is not None:
        try:
            result = store.get_job(conn, record.job_id).result or {}
            elapsed = result.get("elapsed")
        except KeyError:  # the job was deleted
            pass
    # The contribution shares once the model is explained, else the gain importance.
    stored = explanations.get_explanation(conn, record.id)
    top = contribution_shares(stored.payload)[0][:TOP_INPUTS] if stored is not None else []
    hint = "summary.top_inputs_hint_contrib" if top else "summary.top_inputs_hint"
    if not top:
        shares = ((name, _share(value)) for name, value in record.importance.items())
        top = sorted(shares, key=lambda kv: (-kv[1], kv[0]))[:TOP_INPUTS]
    try:
        bundle = serving_bundle_of(request, record)
    except (BundleError, ModelNotFound):  # an unsafe image name, or the manifest is gone
        bundle = None
    return _view(
        request,
        "summary.html",
        ctx,
        record=record,
        rating=rating,
        sentence=_score_sentence(record, rating, baseline),
        elapsed=_clock(elapsed) if isinstance(elapsed, int | float) else None,
        n_trials=len(record.trials),
        top=top,
        top_hint=hint,
        top_max=max([v for _, v in top] + [1e-12]),
        bundle=bundle,
        members=sum(1 for row in record.leaderboard if (row.get("weight") or 0) > 0),
    )


# --- new prediction -----------------------------------------------------------------------


def _model_columns(request: Request, record: ModelRecord):
    """``(input columns, prediction columns)`` from the model's manifest, or None if it is
    unreadable. Nothing is unpickled; the prediction job verifies the artifact."""
    try:
        manifest = read_manifest(_storage(request), record.storage_prefix)
    except UntrustedArtifactError:
        return None
    return manifest.columns, [PREDICT] + [f"p_{label}" for label in manifest.classes or []]


def _predict_view(
    request: Request,
    ctx: Ctx,
    record: ModelRecord,
    *,
    conn=None,
    dataset: Dataset | None = None,
    status: int = 200,
    problem=None,
    missing=None,
    from_dataset: bool = False,
    detail: str | None = None,
) -> Response:
    columns = _model_columns(request, record)
    extra, choices = [], []
    if dataset is not None and columns is not None:
        extra = [n for n in _names(dataset) if n not in set(columns[0])]
    if dataset is None and columns is not None and conn is not None:
        # the datasets of the project that hold every input of the model, newest first
        choices = [
            d
            for d in projects.list_datasets(conn, ctx.project.id)[::-1]
            if set(columns[0]) <= set(_names(d))
        ]
    here = f"/projects/{ctx.project.id}/models/{record.id}/predict"  # for the language switch
    here += f"?dataset={dataset.id}" if dataset is not None else ""
    return _view(
        request,
        "predict.html",
        ctx,
        status=status,
        here=here,
        record=record,
        columns=columns,
        dataset=dataset,
        skipped=skipped_documents(_storage(request), dataset) if dataset else None,
        extra=extra,
        choices=choices,
        limit=_size(request.app.state.settings.max_upload_bytes),
        problem=problem,
        missing=missing,
        from_dataset=from_dataset,
        detail=detail,
    )


@router.get("/projects/{pid}/models/{mid}/predict")
def predict_page(
    request: Request, conn: Conn, pid: str, mid: str, dataset: str | None = None
) -> Response:
    """Upload a CSV, or choose a dataset of the project, to predict on, then (``?dataset=``)
    choose the columns of the result. A dataset that lacks an input of the model is refused,
    as an upload is."""
    ctx = _page(request, conn, pid, "write")
    record = _model(conn, ctx, mid)
    chosen = None if dataset is None else _dataset(conn, ctx, dataset)
    columns = _model_columns(request, record)
    if chosen is not None and columns is not None:
        missing = [c for c in columns[0] if c not in set(_names(chosen))]
        if missing:
            return _predict_view(
                request, ctx, record, conn=conn, status=422, missing=missing, from_dataset=True
            )
    return _predict_view(request, ctx, record, conn=conn, dataset=chosen)


@router.post("/projects/{pid}/models/{mid}/predict")
async def predict_upload(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = await _upload_context(request, conn, pid)
    record = _model(conn, ctx, mid)
    columns = _model_columns(request, record)
    if columns is None:
        return _predict_view(request, ctx, record, status=409)
    try:
        dataset = await _receive_csv(
            request, conn, ctx, DatasetType.TEST, after={"then": "predict", "model_id": record.id}
        )
    except _UploadProblem as problem:
        return _predict_view(
            request, ctx, record, conn=conn, status=problem.status, problem=problem
        )
    if isinstance(dataset, Job):  # a ZIP of images: its page leads back here when done
        return RedirectResponse(f"/projects/{pid}/jobs/{dataset.id}", 303)
    names = set(_names(dataset))
    missing = [c for c in columns[0] if c not in names]
    if missing:  # nothing to predict on: the upload is not kept
        projects.delete_dataset(conn, _storage(request), dataset.id)
        return _predict_view(request, ctx, record, conn=conn, status=422, missing=missing)
    return RedirectResponse(f"/projects/{pid}/models/{record.id}/predict?dataset={dataset.id}", 303)


@router.post("/projects/{pid}/models/{mid}/predict/run")
def predict_run(request: Request, conn: Conn, pid: str, mid: str, form: Posted) -> Response:
    if form is None:
        ctx = _page(request, conn, pid, "write")
        record = _model(conn, ctx, mid)
        problem = _UploadProblem(422, "analysis.error.too_many_fields")
        return _predict_view(request, ctx, record, conn=conn, status=422, problem=problem)
    ctx = _action(request, conn, pid, _text(form, "csrf_token"))
    record = _model(conn, ctx, mid)
    dataset = _dataset(conn, ctx, _text(form, "dataset_id"))
    columns = _model_columns(request, record)
    missing = [c for c in (columns[0] if columns else []) if c not in set(_names(dataset))]
    if missing:
        return _predict_view(
            request, ctx, record, conn=conn, status=422, missing=missing, from_dataset=True
        )
    try:
        job = models.submit_batch_predict(
            conn,
            ctx.auth.user,
            pid,
            record.id,
            dataset.id,
            include_columns=_texts(form, "include"),
            include_contributions=_text(form, "contributions") == "true",
        )
    except (ValueError, PermissionError) as e:
        return _predict_view(
            request, ctx, record, dataset=dataset, status=422, detail=redact(str(e))
        )
    return RedirectResponse(f"/projects/{pid}/jobs/{job.id}", 303)


def _scores(conn, ctx: Ctx, job: Job) -> dict | None:
    """The scores of a prediction of data that held the answers, each metric next to the one
    of the cross-validation (None when the model has none of that name, or is gone)."""
    found = (job.result or {}).get("scores")
    if not found:
        return None
    try:
        record = models.get_model(conn, job.payload.get("model_id"))
    except models.ModelNotFound:
        record = None
    validated = record.metrics if record and record.project_id == ctx.project.id else {}
    other = set(found.get("not_comparable", []))
    rows = [
        (name, value, None if name in other else validated.get(name))
        for name, value in found["metrics"].items()
        if not name.startswith("auc_class[")  # by position: no name to show
    ]
    return {**found, "table": rows}


def _notice_figures(column: dict) -> dict:
    """One column of a notice about the rows to predict, its figures as the text shows them."""
    shown = {"column": column["column"]}
    for name in ("trained", "now", "share"):
        if name in column:
            shown[name] = f"{column[name]:.0%}"
    for name in ("low", "high"):
        if name in column:
            shown[name] = number_text(column[name])
    return shown


def row_notice_text(data: dict, lang: str) -> str:
    """A notice about the rows to predict in ``lang``, written from its figures; its own
    (English) message when it comes without them."""
    kind, columns = data.get("kind"), data.get("columns")
    if not columns:
        return str(data.get("message", ""))
    shown = i18n.t("result.notice.separator", lang).join(
        i18n.t(f"result.notice.{kind}_column", lang, **_notice_figures(column))
        for column in columns[:SHOWN_COLUMNS]
    )
    if len(columns) > SHOWN_COLUMNS:
        shown += " " + i18n.t("result.notice.more", lang, n=len(columns) - SHOWN_COLUMNS)
    auc = f"{data['auc']:.2f}" if "auc" in data else ""
    return i18n.t(f"result.notice.{kind}", lang, columns=shown, auc=auc)


@router.get("/projects/{pid}/jobs/{jid}/result")
def prediction_result(request: Request, conn: Conn, pid: str, jid: str) -> Response:
    ctx = _page(request, conn, pid)
    job = _job(conn, ctx, jid)
    if job.kind != "batch_predict":
        raise UiError(404, "error.not_found")
    if job.status != JobStatus.DONE:
        return RedirectResponse(f"/projects/{pid}/jobs/{job.id}", 303)
    dataset = _dataset(conn, ctx, str((job.result or {}).get("dataset_id", "")))
    names = _names(dataset)
    contributions = None
    if job.payload.get("include_contributions") is True:
        # contrib_* columns come after the predictions (colliding inputs were renamed):
        # previewed apart, behind a disclosure, so the predictions stay in view
        found = [n for n in names if n.startswith("contrib_")]
        names = [n for n in names if not n.startswith("contrib_")]
        shown = found[:RESULT_CONTRIB_COLUMNS]
        contributions = {
            "preview": _preview(request, dataset, RESULT_PREVIEW_ROWS, shown),
            "total": len(found),
            "more": len(found) - len(shown),
            "reasons": "reason_1" in names,
        }
    admin = _admin(ctx)
    # notices about the rows to predict
    warnings = [
        row_notice_text(event_out(event_id, event, admin=admin)["data"], language(request))
        for event_id, event in store.events_since(conn, job.id)
        if event.type == "notice" and event.data.get("kind") in ROW_NOTICES
    ]
    return _view(
        request,
        "result.html",
        ctx,
        job=job,
        dataset=dataset,
        warnings=warnings,
        preview=_preview(request, dataset, RESULT_PREVIEW_ROWS, names),
        contributions=contributions,
        model_id=job.payload.get("model_id"),
        scores=_scores(conn, ctx, job),
        scores_withheld=(job.result or {}).get("scores_withheld") is True,
        known_metrics=engine_metrics.REGISTRY,
        why_gate=_why_gate(request, conn, job),
    )


# --- why: each row's reasons ----------------------------------------------------------------


class Refused(Exception):
    """Why an explanation cannot be computed here: the i18n key shown, and a detail."""

    def __init__(self, key: str, detail: str | None = None):
        super().__init__(key)
        self.key, self.detail = key, detail


@contextmanager
def refusals() -> Iterator[None]:
    """``LiveModels``' and the engine's refusals of an explanation request as ``Refused``,
    as the API maps them to its error codes."""
    try:
        yield
    except Untrusted:
        raise Refused("explain.untrusted") from None
    except Busy:
        raise Refused("explain.busy") from None
    except TooLarge:
        raise Refused("explain.too_large") from None
    except explain.TextTooLong:
        raise Refused("explain.long_text") from None
    except ModelNotFound:
        raise Refused("explain.model_gone") from None
    except UntrustedArtifactError:
        raise Refused("explain.broken") from None
    except IncompatibleModelError:
        raise Refused("explain.incompatible") from None
    except ValueError as e:  # PredictInputError, ConfigError and the engine's limits
        if isinstance(e, pa.ArrowException | UnicodeError):
            raise
        raise Refused("explain.failed", redact(str(e))) from None


def _signed(value: float, decimals: int) -> str:
    return f"{value:+,.{decimals}f}".replace("-", "−")


def _why_row(columns, values, bias: float, prediction: float, inputs, percent: bool) -> dict:
    """One row's reasons, from the average prediction (``bias``) to ``prediction``: the
    ``WHY_TOP`` columns with the largest effect (``values``), then the rest summed as other
    columns. Classification in percent and percentage points, regression in target units,
    all with one number of decimals per row; ``meter`` is the effect's size out of 1,000."""
    scale = 100.0 if percent else 1.0
    with np.errstate(over="ignore", invalid="ignore"):  # checked just below
        values = np.asarray(values, dtype=float) * scale
    bias, prediction = bias * scale, prediction * scale
    if not (np.isfinite(values).all() and math.isfinite(bias) and math.isfinite(prediction)):
        raise ValueError("the contributions are not finite numbers")
    if percent:
        decimals = 1
    else:
        largest = max(abs(prediction), abs(bias), float(np.abs(values).max(initial=0.0)))
        decimals = min(6, max(0, 2 - math.floor(math.log10(largest)))) if largest > 0 else 2
    order = np.argsort(-np.abs(values), kind="stable")
    top, rest = order[:WHY_TOP], order[WHY_TOP:]
    other = float(values[rest].sum()) if len(rest) else None
    biggest = max([abs(float(values[i])) for i in top] + [abs(other or 0.0)])

    def meter(value: float) -> int:
        return round(abs(value) / biggest * 1000) if biggest > 0 else 0

    unit = "%" if percent else ""
    return {
        "start": f"{bias:,.{decimals}f}{unit}",
        "total": f"{prediction:,.{decimals}f}{unit}",
        "items": [
            {
                "column": columns[i],
                "input": inputs[i],
                "text": _signed(float(values[i]), decimals),
                "up": values[i] >= 0,
                "meter": meter(float(values[i])),
            }
            for i in top
        ],
        "other": None
        if other is None
        else {
            "n": len(rest),
            "text": _signed(other, decimals),
            "up": other >= 0,
            "meter": meter(other),
        },
    }


def _why_view(request: Request, conn, job: Job, lang: str) -> dict:
    """The first ``WHY_ROWS`` rows of the prediction's source data with their reasons, or a
    ``message`` saying why there are none."""
    url = f"/projects/{job.project_id}/jobs/{job.id}/result/why"
    view: dict = {"url": url}
    record = _job_model(conn, job)
    if record is None:
        return view | {"message": "why.no_model"}
    dataset = None
    if (dataset_id := _payload_id(job.payload.get("dataset_id"))) is not None:
        try:
            dataset = projects.get_dataset(conn, dataset_id)
        except DatasetNotFound:
            pass
    live = request.app.state.live_models
    try:
        with refusals():
            live.check(record)
            columns = model_columns(record)
            if (
                dataset is None
                or dataset.project_id != job.project_id
                or not set(columns) <= set(_names(dataset))
            ):
                raise Refused("why.no_dataset")
            with live.use(record) as model:
                rows = explain.contribution_rows(model, WHY_ROWS)
                if rows == 0:
                    raise Refused("why.too_wide")
                try:
                    frame = read_dataset_rows(_storage(request), dataset, 0, rows, columns)
                except KeyError:  # storage: the file is gone (its message would name the key)
                    raise Refused("why.no_dataset") from None
                frame = frame.iloc[: explain.text_rows(frame)]  # fewer of long texts
                check_inputs(model, frame)
                c = explain.contributions(model, frame)
    except Refused as e:
        return view | {"message": e.key, "detail": e.detail, "retry": e.key == "explain.busy"}
    percent = record.task == "classification"
    binary = percent and len(c.outputs) == 1
    out = []
    for i, slot in enumerate(c.slots().tolist()):
        inputs = [cell(frame[n].iloc[i]) if n in frame.columns else None for n in c.columns]
        try:
            row = _why_row(
                c.columns,
                c.values[i, slot],
                float(c.bias[i, slot]),
                float(c.prediction[i, slot]),
                inputs,
                percent,
            )
        except ValueError as e:
            return view | {"message": "explain.failed", "detail": str(e), "retry": True}
        row["label"] = str(c.outputs[slot])
        out.append(row)
    kind = "positive" if binary else ("class" if percent else "value")
    return view | {
        "rows": out,
        "kind": kind,
        "target": record.target,
        "ensemble": record.best_model == "Ensemble",
    }


def _payload_id(value) -> int | None:
    """An id as a job payload holds it: a positive int, else None."""
    return value if type(value) is int and 1 <= value <= MAX_ID else None


def _job_model(conn, job: Job) -> ModelRecord | None:
    """The model a job names in its payload, when it still exists in the job's project."""
    model_id = _payload_id(job.payload.get("model_id"))
    if model_id is None:
        return None
    try:
        record = models.get_model(conn, model_id)
    except ModelNotFound:
        return None
    return record if record.project_id == job.project_id else None


def _why_gate(request: Request, conn, job: Job) -> str | None:
    """Whether the result page loads the reasons by itself (None), shows why it cannot
    instead (an i18n key: the request would only be refused), or waits for a click
    (``"click"``: a model costly to explain here). Read from the record and the manifest;
    nothing is loaded. The fragment still makes its own checks."""
    record = _job_model(conn, job)
    if record is None:
        return None
    if not record.trusted:
        return "explain.untrusted"
    live = request.app.state.live_models
    try:
        if _storage(request).size(record.storage_prefix + MODEL_FILE) > live.max_bytes:
            return "explain.too_large"
        manifest = read_manifest(_storage(request), record.storage_prefix)
    except (KeyError, UntrustedArtifactError):  # gone or broken: the fragment says so
        return None
    classes = len(manifest.classes or [])
    width = (classes if classes > 2 else 1) * max(1, len(manifest.columns))
    if width > explain.CELLS:
        return "why.too_wide"
    return "click" if width * WHY_ROWS * WHY_HEAVY > explain.CELLS else None


@router.get("/projects/{pid}/jobs/{jid}/result/why")
def prediction_why(request: Request, conn: Conn, pid: str, jid: str) -> Response:
    """The fragment of the result page explaining its first rows (computed when asked for:
    the result page loads it once, never polling). Whatever goes wrong is a message with a
    retry button, at status 200, so HTMX swaps it in."""
    ctx = _page(request, conn, pid)
    job = _job(conn, ctx, jid)
    if job.kind != "batch_predict":
        raise UiError(404, "error.not_found")
    try:
        view = _why_view(request, conn, job, language(request))
    except Exception:
        log.exception("the reasons of job %s could not be shown", job.id)
        url = f"/projects/{job.project_id}/jobs/{job.id}/result/why"
        view = {"url": url, "message": "explain.failed", "retry": True}
    return render(request, "_why.html", ctx.auth, ctx=ctx, why=view)
