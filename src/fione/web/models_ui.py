"""The AutoML model screens: the project's models (leaderboard), the model page (overview,
leaderboard, importance, trial history, metrics, serving), export and import, and the
project export job.

Same services and authorization as the API: reading a model needs read access, deleting it
write access; exporting needs read access; importing is for administrators only (checked
before anything else, as the API's dependency does). Everything shown comes from the stored
model record, capped; nothing is recomputed or unpickled per request.
"""

import json
import logging
import math
import re

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from fione import i18n
from fione.api import routes_models
from fione.api.deps import Conn, cookie_auth, request_host
from fione.api.downloads import tmp_dir
from fione.api.routes_jobs import EXPORT_KIND, start_export
from fione.api.routes_models import (
    export_response,
    import_upload,
    mlflow_response,
    serving_bundle_of,
    too_large_for_import,
)
from fione.api.schemas import job_out
from fione.api.security import origin_matches, tokens_equal
from fione.auth.roles import Role
from fione.engine import diagnostics, threshold
from fione.engine import explain as engine_explain
from fione.engine import metrics as engine_metrics
from fione.engine.artifact import UntrustedArtifactError
from fione.engine.automl import MEDIAN_ORDER
from fione.engine.config import ConfigError, TrainConfig
from fione.jobs import store
from fione.jobs.store import JobStatus
from fione.models import aliases, explanations
from fione.models import service as models
from fione.models.bundle import BundleError
from fione.models.explanations import model_columns
from fione.models.mlflow_export import NotExportable
from fione.models.service import ModelNotFound, ModelRecord
from fione.models.transfer import ModelImportError
from fione.modules.registry import redact
from fione.predict.batch import check_inputs
from fione.projects import ingest
from fione.projects import service as projects
from fione.projects.service import DatasetNotFound, DatasetType
from fione.web.access import Ctx, action, area, context, dataset_in, model_in, page, same_site
from fione.web.automl import Posted, _chart, _int_param, _text
from fione.web.easyml import (
    Refused,
    _baseline,
    _clock,
    _ratings,
    _score_sentence,
    _share,
    contribution_shares,
    finite,
    refusals,
)
from fione.web.uploads import UploadFormError, UploadProblem, read_form
from fione.web.views import UiError, language, render, size_text

log = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

MODELS_PER_PAGE = 50
COMPARE_MODELS = 30  # models per comparison chart
LEADERBOARD_ROWS = 50
IMPORTANCE_ROWS = 20
TRIAL_POINTS = 2000  # trials drawn and listed at most
PARAMS_SHOWN = 6  # hyperparameters summarised per leaderboard row
MAIN_METRIC = {"classification": "accuracy", "regression": "rmse"}
FAMILY_TRIAL = re.compile(r"^(?P<family>.+)_(?P<trial>[0-9]{1,9})$")


def _view(request: Request, template: str, ctx: Ctx, **context) -> Response:
    status = context.pop("status", 200)
    return render(
        request,
        template,
        ctx.auth,
        status=status,
        ctx=ctx,
        nav="projects",
        section="models",
        **context,
    )


# A stored number as a float, None when it is not finite or beyond the float range.
_number = finite


# --- the project's models -----------------------------------------------------------------


def _latest_export(conn, pid: str) -> dict | None:
    """The project's newest export job, with a download only when it is the newest finished
    one (the API keeps only that zip)."""
    jobs = store.page_jobs(conn, pid, kind=EXPORT_KIND, limit=1)
    if not jobs:
        return None
    job = jobs[0]
    return {"job": job, "download": job.status == JobStatus.DONE}


def _models_view(request: Request, conn, ctx: Ctx, *, status=200, export_error=None):
    pid = ctx.project.id
    records = models.list_models_brief(conn, pid)
    ratings = _ratings(request, conn, records)
    ranked = sorted(records, key=lambda r: (-ratings[r.id].stars, -r.created_at, -r.id))
    pages = max(1, math.ceil(len(ranked) / MODELS_PER_PAGE))
    number = _int_param(request.query_params.get("page"), 1, 1, pages)
    shown = ranked[(number - 1) * MODELS_PER_PAGE : number * MODELS_PER_PAGE]
    lang = language(request)
    charts = []
    for task, metric in MAIN_METRIC.items():  # one chart per task: their metrics differ
        rows = [(r.name, _number(r.metrics.get(metric))) for r in ranked if r.task == task]
        rows = [(name, value) for name, value in rows if value is not None][:COMPARE_MODELS]
        if rows:
            charts.append(
                _chart(
                    "hbar",
                    [name for name, _ in rows],
                    [round(value, 6) for _, value in rows],
                    i18n.t(f"models.compare.{task}", lang, n=len(rows)),
                    i18n.t(f"metric.{metric}", lang),
                    "",
                )
            )
    return _view(
        request,
        "models.html",
        ctx,
        status=status,
        here=f"/projects/{pid}/models",  # the switches never return to the POST-only export
        rows=[
            {
                "record": r,
                "rating": ratings[r.id],
                "metric": MAIN_METRIC.get(r.task),
                "score": _number(r.metrics.get(MAIN_METRIC.get(r.task, ""))),
            }
            for r in shown
        ],
        total=len(ranked),
        page_number=number,
        pages=pages,
        charts=charts,
        export=_latest_export(conn, pid),
        export_error=export_error,
    )


@router.get("/projects/{pid}/models")
def models_page(request: Request, conn: Conn, pid: str) -> Response:
    return _models_view(request, conn, page(request, conn, pid))


@router.post("/projects/{pid}/models/export")
def export_all(request: Request, conn: Conn, pid: str, form: Posted) -> Response:
    """Queue the project export (read access is enough, as in the API; one at a time)."""
    ctx = action(request, conn, pid, _text(form, "csrf_token"), "read")
    job = start_export(conn, ctx.auth.user, pid)
    if job is None:
        return _models_view(request, conn, ctx, status=409, export_error="models.export.busy")
    return RedirectResponse(f"/projects/{pid}/jobs/{job.id}", 303)


# --- import (administrators only) ---------------------------------------------------------


def _import_context(request: Request, conn, pid: str) -> Ctx:
    """The session, then the admin role (403 for everyone else, project owners included, as
    the API's admin dependency answers before it looks at the project), then the project."""
    auth = cookie_auth(request, conn)
    if auth is None:
        raise UiError(401, "error.session")
    if auth.user.role != Role.ADMIN:
        raise UiError(403, "error.admin_only")
    return context(conn, auth, pid, "read")


def _import_view(request: Request, ctx: Ctx, *, status=200, problem=None) -> Response:
    return _view(
        request,
        "model_import.html",
        ctx,
        status=status,
        problem=problem,
        # the export cap, or the upload limit when that is smaller: the body limit refuses first
        limit=size_text(
            min(routes_models.MAX_ARCHIVE_BYTES, request.app.state.settings.max_upload_bytes)
        ),
    )


@router.get("/projects/{pid}/models/import")
def import_page(request: Request, conn: Conn, pid: str) -> Response:
    return _import_view(request, _import_context(request, conn, pid))


@router.post("/projects/{pid}/models/import")
async def import_model(request: Request, conn: Conn, pid: str) -> Response:
    ctx = _import_context(request, conn, pid)
    if not origin_matches(request.headers.get("origin"), request_host(request)):
        raise UiError(403, "error.forbidden")
    if too_large_for_import(request):  # before anything is read
        return _import_view(
            request, ctx, status=413, problem=UploadProblem(413, "import.error.too_large")
        )
    try:
        form = await read_form(request, tmp_dir(request.app.state.settings), max_fields=2)
    except UploadFormError:
        return _import_view(
            request, ctx, status=400, problem=UploadProblem(400, "upload.error.form")
        )
    try:
        token = form.get("csrf_token")
        if not tokens_equal(ctx.auth.session.csrf, token if isinstance(token, str) else None):
            raise UiError(403, "error.csrf")
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            problem = UploadProblem(422, "import.error.missing")
            return _import_view(request, ctx, status=422, problem=problem)
        # the archive cap is the API's (one value, read at the call: tests patch it there)
        if upload.size is not None and upload.size > routes_models.MAX_ARCHIVE_BYTES:
            problem = UploadProblem(413, "import.error.too_large")
            return _import_view(request, ctx, status=413, problem=problem)
        trust = form.get("trust_foreign") == "true"

        def run() -> ModelRecord:
            return import_upload(request, conn, ctx.auth.user, pid, upload, trust)

        try:
            record = await run_in_threadpool(run)
        except UntrustedArtifactError as e:
            problem = UploadProblem(422, "import.error.untrusted", redact(str(e)))
            return _import_view(request, ctx, status=422, problem=problem)
        except ModelImportError as e:
            if str(e) == "file too large":  # the service's own spool, with the same cap
                problem = UploadProblem(413, "import.error.too_large")
                return _import_view(request, ctx, status=413, problem=problem)
            problem = UploadProblem(422, "import.error.invalid", redact(str(e)))
            return _import_view(request, ctx, status=422, problem=problem)
    finally:
        await form.close()
    return RedirectResponse(f"/projects/{pid}/models/{record.id}", 303)


# --- the model page -----------------------------------------------------------------------


def _params(text) -> str:
    """A short ``name=value`` summary of a trial's hyperparameters (stored as JSON text)."""
    try:
        params = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return ""
    if not isinstance(params, dict):
        return ""
    items = []
    for key, value in list(params.items())[:PARAMS_SHOWN]:
        shown = f"{value:.4g}" if isinstance(value, float) else str(value)
        items.append(f"{key}={shown[:24]}")
    return ", ".join(items)


def _leaderboard(record: ModelRecord) -> list[dict]:
    """The stored per-family rows, with the winning trial's parameters where they can be
    matched (``Family_N`` names the trial)."""
    trials = {}
    for row in record.trials[:TRIAL_POINTS] if isinstance(record.trials, list) else []:
        if isinstance(row, dict):
            trials[(row.get("family"), row.get("trial"))] = row.get("params")
    rows = []
    for row in (
        record.leaderboard[:LEADERBOARD_ROWS] if isinstance(record.leaderboard, list) else []
    ):
        if not isinstance(row, dict):
            continue
        model = str(row.get("model", ""))
        found = FAMILY_TRIAL.match(model)
        params = ""
        if found:
            params = _params(trials.get((found["family"], int(found["trial"]))))
        rows.append(
            {
                "model": model,
                "family": str(row.get("family", "")),
                "cv_score": _number(row.get("cv_score")),
                "cv_std": _number(row.get("cv_std")),
                "train_secs": _number(row.get("train_secs")),
                "weight": _number(row.get("weight")),
                "params": params,
            }
        )
    return rows


def _history(record: ModelRecord, lang: str) -> dict | None:
    """The trials in the order they ran (trial numbers restart per family), as one point
    series per family plus the best score so far."""
    rows = record.trials[:TRIAL_POINTS] if isinstance(record.trials, list) else []
    series: dict[str, list] = {}
    labels, values, best, best_points = [], [], math.inf, []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or row.get("state") != "complete":
            continue
        score = _number(row.get("score"))
        if score is None:
            continue
        family = str(row.get("family", ""))
        if family in MEDIAN_ORDER:  # its score is a pinball loss, not the squared error
            continue
        series.setdefault(family, []).append([index, round(score, 6)])
        labels.append(f"{family} #{index}")
        values.append(round(score, 6))
        best = min(best, score)
        best_points.append([index, round(best, 6)])
    if not values:
        return None
    return {
        "type": "scatter",
        "series": [{"name": name, "points": points} for name, points in series.items()],
        "line": {"name": i18n.t("model.history.best", lang), "points": best_points},
        "labels": labels,
        "values": values,
        "label": i18n.t("model.history.chart", lang, n=len(values)),
        "x_name": i18n.t("model.history.trial", lang),
        "y_name": i18n.t("model.history.loss", lang),
    }


_SHOWN_WHEN_SET = (
    "algorithms",
    "exclude_algorithms",
    "weight_column",
    "monotone_constraints",
    "additive",
)


def _config(record: ModelRecord) -> list[tuple[str, tuple[str, str | None]]]:
    """The training settings in ``TrainConfig`` order (unknown keys left out), each as
    ``(text, i18n key)``: flags, the task and metrics are shown in words."""
    config = record.config if isinstance(record.config, dict) else {}
    out = []
    for name in TrainConfig.__dataclass_fields__:
        if name not in config or (
            name in ("cost_miss", "cost_false_alarm") and config[name] is None
        ):
            continue
        if name in _SHOWN_WHEN_SET and not config.get(name):
            continue
        if name.startswith("embedding_") and not config.get("embedding_backend"):
            continue  # the settings of a backend that is not used
        if name == "embedding_extra" and not config.get(name):
            continue
        value, key = config[name], None
        if isinstance(value, bool):
            key = "common.yes" if value else "common.no"
        elif name == "task" and value in ("auto", "classification", "regression"):
            key = f"train.task.{value}"
        elif name == "decision" and value in ("argmax", "balanced", "tuned", "cost"):
            key = f"train.decision.{value}"
        elif name == "target_transform" and value in ("none", "log1p", "auto"):
            key = f"train.transform.{value}"
        elif name in ("stopping_metric", "sort_metric") and isinstance(value, str):
            known = value.lower() == "auto" or value.lower() in engine_metrics.REGISTRY
            key = f"train.metric.{value.lower()}" if known else None
        if name == "embedding_extra":
            value = ", ".join(
                f"{v['model']} ({v['layer']})" if "layer" in v else str(v["model"]) for v in value
            )
        if name == "monotone_constraints" and isinstance(value, dict):
            value = ", ".join(
                f"{column} {'↑' if sign == 1 else '↓'}" for column, sign in value.items()
            )
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value) or "—"
        out.append((name, ("—" if value is None else str(value), key)))
    return out


def _sort_metric(record: ModelRecord) -> str | None:
    config = record.config if isinstance(record.config, dict) else {}
    try:
        return engine_metrics.resolve(
            str(config.get("sort_metric", "auto")),
            record.task,
            "sort",
            config.get("quantile"),
            config.get("event_column") is not None,
        )
    except (ConfigError, KeyError):
        return None


# --- the metrics tab: the training-time diagnostics ----------------------------------------
#
# The stored diagnostics (``engine.diagnostics``) are read as untrusted data: an imported
# record is checked only for its version, task and size. Each part is checked and capped here
# again; a part that does not fit is left out (and said so), and the page never fails on it.

LABEL_CHARS = 100  # of a class label shown
SHARE_LEVELS = (0.1, 0.25, 0.5, 0.75)  # confusion cell shades cm-1..cm-5 (cm-0: no rows)
DIAGNOSTIC_PARTS = {
    "confusion",
    "per_class",
    "roc_chart",
    "pr_chart",
    "calibration_chart",
    "residual_chart",
    "scatter_chart",
}


class _Unreadable(Exception):
    """A part of the stored diagnostics that cannot be shown."""


# What a malformed part can raise while it is read (beyond the explicit checks).
_PART_ERRORS = (
    _Unreadable,
    TypeError,
    ValueError,
    KeyError,
    IndexError,
    AttributeError,
    ArithmeticError,
)


def _count(value) -> int:
    if type(value) is not int or value < 0:
        raise _Unreadable
    return value


def _unit(value) -> float:
    """A rate or probability: finite, in [0, 1]."""
    number = _number(value)
    if number is None or not 0 <= number <= 1:
        raise _Unreadable
    return number


def _finite(value) -> float:
    number = _number(value)
    if number is None:
        raise _Unreadable
    return number


def _fmt(value: float) -> str:
    return f"{value:.4g}"


def _labels(value) -> list[str] | None:
    """The class labels as display text, or None when they are not a list of plain values."""
    if not isinstance(value, list) or not value:
        return None
    if not all(v is None or isinstance(v, str | int | float | bool) for v in value):
        return None
    out = []
    for v in value:
        text = str(v)
        out.append(text if len(text) <= LABEL_CHARS else text[: LABEL_CHARS - 1] + "…")
    return out


def _pairs(part, keys: tuple[str, str], cap: int, check, least: int = 2) -> list[list[float]]:
    """Two equally long stored arrays as ``[x, y]`` points (the first ``cap``)."""
    if not isinstance(part, dict):
        raise _Unreadable
    xs, ys = part.get(keys[0]), part.get(keys[1])
    if not isinstance(xs, list) or not isinstance(ys, list) or len(xs) != len(ys):
        raise _Unreadable
    points = [[check(x), check(y)] for x, y in zip(xs[:cap], ys[:cap], strict=True)]
    if len(points) < least:
        raise _Unreadable
    return points


def _level(share: float) -> int:
    if share <= 0:
        return 0
    return 1 + sum(share > edge for edge in SHARE_LEVELS)


def _percent(share: float) -> str:
    """A share as a whole percentage, never rounded to 0% or 100% when it is neither."""
    text = f"{share * 100:.0f}%"
    if text == "0%" and share > 0:
        return "<1%"
    if text == "100%" and share < 1:
        return ">99%"
    return text


def _confusion(part, labels: list[str] | None, lang: str) -> dict:
    if labels is None or not isinstance(part, dict):
        raise _Unreadable
    classes, matrix = part.get("classes"), part.get("matrix")
    size = len(classes) if isinstance(classes, list) else 0
    if not 2 <= size <= diagnostics.MAX_CONFUSION + 1 or not isinstance(matrix, list):
        raise _Unreadable
    if len(matrix) != size:
        raise _Unreadable
    names = []
    for index in classes:
        if type(index) is not int or not (index == -1 or 0 <= index < len(labels)):
            raise _Unreadable
        names.append(i18n.t("model.diag.other", lang) if index == -1 else labels[index])
    rows = []
    for row in matrix:
        if not isinstance(row, list) or len(row) != size:
            raise _Unreadable
        counts = [_count(n) for n in row]
        total = sum(counts)
        shares = [n / total if total else 0.0 for n in counts]
        rows.append(
            [
                {"count": n, "share": share, "share_text": _percent(share), "level": _level(share)}
                for n, share in zip(counts, shares, strict=True)
            ]
        )
    return {"labels": names, "rows": rows, "other": -1 in classes}


def _per_class(part, labels: list[str] | None, truncated) -> dict:
    if labels is None or not isinstance(part, list) or not part:
        raise _Unreadable
    rows = []
    for row in part[: diagnostics.MAX_PER_CLASS]:
        if not isinstance(row, dict):
            raise _Unreadable
        index = row.get("class")
        if type(index) is not int or not 0 <= index < len(labels):
            raise _Unreadable
        figures = {
            key: None if row.get(key) is None else _unit(row.get(key))
            for key in ("precision", "recall", "f1")
        }
        rows.append({"label": labels[index], **figures, "support": _count(row.get("support"))})
    return {"rows": rows, "truncated": truncated is True}


def _lines(points, label: str, x_name: str, y_name: str, lang: str, diagonal=None) -> dict:
    """A ``lines`` chart of one curve on the unit square, with an optional faint diagonal."""
    series = [{"name": i18n.t("model.diag.curve", lang), "points": points}]
    if diagonal:
        series.append({"name": diagonal, "points": [[0, 0], [1, 1]], "faint": True})
    return {
        "type": "lines",
        "x_type": "value",
        "series": series,
        "labels": [_fmt(x) for x, _ in points],
        "values": [y for _, y in points],
        "label": label,
        "x_name": x_name,
        "y_name": y_name,
        "x_min": 0,
        "x_max": 1,
        "y_min": 0,
        "y_max": 1,
    }


def _calibration(part, positive: str, lang: str) -> dict:
    if not isinstance(part, list):
        raise _Unreadable
    points = []
    for row in part[: diagnostics.CALIBRATION_BINS]:
        if not isinstance(row, dict):
            raise _Unreadable
        points.append([_unit(row.get("predicted")), _unit(row.get("observed"))])
    if not points:
        raise _Unreadable
    return _lines(
        points,
        i18n.t("model.diag.calibration_chart", lang, positive=positive, n=len(points)),
        i18n.t("model.diag.predicted_p", lang),
        i18n.t("model.diag.observed", lang),
        lang,
        diagonal=i18n.t("model.diag.perfect", lang),
    )


def _residuals(part, lang: str) -> dict:
    if not isinstance(part, dict):
        raise _Unreadable
    edges, counts = part.get("edges"), part.get("counts")
    if not isinstance(edges, list) or not isinstance(counts, list):
        raise _Unreadable
    if not 1 <= len(counts) <= diagnostics.RESIDUAL_BINS or len(edges) != len(counts) + 1:
        raise _Unreadable
    edges = [_finite(edge) for edge in edges]
    return _chart(
        "bar",
        [_fmt((low + high) / 2) for low, high in zip(edges, edges[1:], strict=False)],
        [_count(n) for n in counts],
        i18n.t("model.diag.residual_chart", lang, n=len(counts)),
        i18n.t("model.diag.residual", lang),
        i18n.t("model.diag.rows_axis", lang),
    )


def _deciles(part) -> list[tuple[float, float]]:
    """The stored ``by_decile`` summary as ``(mean predicted, mean residual)`` rows."""
    if not isinstance(part, list) or not part:
        raise _Unreadable
    rows = []
    for row in part[: diagnostics.DECILES]:
        if not isinstance(row, dict):
            raise _Unreadable
        rows.append((_finite(row.get("predicted_mean")), _finite(row.get("residual_mean"))))
    return rows


def _scatter(part, deciles: list[tuple[float, float]] | None, lang: str) -> dict:
    """The sampled points, drawn whole; their text alternative is the decile summary when it
    is stored (10 rows over every row, rather than 2,000), else the points. Values are shown
    as stored (the engine rounded them to their spread), never re-rounded."""
    points = _pairs(part, ("actual", "predicted"), diagnostics.MAX_POINTS, _finite, least=1)
    low = min(min(point) for point in points)
    high = max(max(point) for point in points)
    if deciles:
        labels = [str(predicted) for predicted, _ in deciles]
        values = [residual for _, residual in deciles]
        table = {
            "caption": i18n.t("model.diag.deciles", lang),
            "x_name": i18n.t("model.diag.decile_predicted", lang),
            "y_name": i18n.t("model.diag.decile_residual", lang),
        }
    else:
        labels = [str(actual) for actual, _ in points]
        values = [predicted for _, predicted in points]
        table = None
    return {
        "type": "scatter",
        "series": [{"name": i18n.t("model.diag.sample", lang), "points": points}],
        "line": {
            "name": i18n.t("model.diag.diagonal", lang),
            "points": [[low, low], [high, high]],
            "step": False,
        },
        "labels": labels,
        "values": values,
        "label": i18n.t("model.diag.scatter_chart", lang, n=f"{len(points):,}"),
        "x_name": i18n.t("model.diag.actual", lang),
        "y_name": i18n.t("model.diag.predicted", lang),
        "table": table,
    }


# --- the decision threshold: the counts and the profit at the thresholds of the ROC curve ------

OUTCOMES = ("tp", "fp", "fn", "tn")
MAX_VALUE = 1e12  # of one row of an outcome
QUERY_CHARS = 40  # of a form value kept


def _asked(query, name: str, low: float, high: float) -> tuple[str, float | None, bool]:
    """A number of the query as (text for the form, number or None, whether it is unusable)."""
    text = query.get(name, "").strip()[:QUERY_CHARS]
    if not text:
        return "", None, False
    try:
        number = float(text)
    except ValueError:
        return text, None, True
    usable = low <= number <= high  # False for NaN
    return text, number if usable else None, not usable


def _money(value: float) -> str:
    return f"{value:,.0f}" if value == round(value) else f"{value:,.2f}"


def _threshold(roc, per_class, positive: str, query, lang: str) -> dict:
    """The threshold card: its form and, for what the query asks, the counts (and the profit)
    at the most profitable stored threshold and at the asked one."""
    if not isinstance(roc, dict) or not isinstance(per_class, list):
        raise _Unreadable
    curve = [roc.get(key) for key in ("threshold", "fpr", "tpr")]
    if not all(isinstance(part, list) for part in curve) or len({len(p) for p in curve}) != 1:
        raise _Unreadable
    curve = [[_unit(v) for v in part[: diagnostics.MAX_CURVE_POINTS]] for part in curve]
    support = {
        row.get("class"): _count(row.get("support")) for row in per_class if isinstance(row, dict)
    }
    if len(curve[0]) < 2 or not {0, 1} <= support.keys():
        raise _Unreadable
    points = threshold.points(*curve, positives=support[1], negatives=support[0])

    fields, values, invalid = {}, {}, False
    for name in OUTCOMES:
        fields[f"value_{name}"], values[name], bad = _asked(
            query, f"value_{name}", -MAX_VALUE, MAX_VALUE
        )
        invalid |= bad
    fields["threshold"], at_asked, bad = _asked(query, "threshold", 0.0, 1.0)
    invalid |= bad
    view = {"positive": positive, "fields": fields, "invalid": invalid, "rows": [], "chart": None}
    if invalid:
        return view
    given = any(value is not None for value in values.values())
    values = {name: value or 0.0 for name, value in values.items()}

    def row(key: str, index: int) -> dict:
        point = points[index]
        predicted = point.tp + point.fp
        actual = point.tp + point.fn
        return {
            "name": i18n.t(f"model.diag.threshold.{key}", lang),
            "threshold": f"{point.threshold:.4g}"
            if index
            else i18n.t("model.diag.threshold.above_all", lang),
            "counts": [f"{n:,}" for n in point[1:]],
            "precision": f"{point.tp / predicted:.3f}" if predicted else "—",
            "recall": f"{point.tp / actual:.3f}" if actual else "—",
            "profit": _money(point.profit(**values)) if given else "—",
        }

    if given:
        view["rows"].append(row("best", threshold.best(points, **values)))
        chart = sorted([p.threshold, p.profit(**values)] for p in points[1:])
        view["chart"] = {
            "type": "lines",
            "x_type": "value",
            "series": [{"name": i18n.t("model.diag.threshold.profit", lang), "points": chart}],
            "labels": [_fmt(x) for x, _ in chart],
            "values": [y for _, y in chart],
            "label": i18n.t("model.diag.threshold.chart", lang, positive=positive),
            "x_name": i18n.t("model.diag.threshold.threshold", lang),
            "y_name": i18n.t("model.diag.threshold.profit", lang),
            "x_min": 0,
            "x_max": 1,
        }
    if at_asked is not None:
        view["rows"].append(row("asked", threshold.at(points, at_asked)))
    return view


def _diagnostics_view(record: ModelRecord, lang: str, query) -> dict | None:
    """What the metrics tab shows of ``record.diagnostics``: ``confusion``, ``per_class``,
    ``roc_chart``, ``pr_chart``, ``calibration_chart`` (binary), ``residual_chart`` and
    ``scatter_chart`` (regression), each left out when it is missing or malformed
    (``partial``: a stored part was left out), plus the ``rows`` note. None when nothing can
    be shown."""
    found = record.diagnostics
    if not isinstance(found, dict) or type(found.get("version")) is not int:
        return None
    if found["version"] != diagnostics.VERSION or found.get("task") != record.task:
        return None
    view: dict = {}
    partial = False

    def add(name: str, key: str, build) -> None:
        nonlocal partial
        if key not in found:
            return
        try:
            view[name] = build(found[key])
        except _PART_ERRORS:
            partial = True

    if record.task == "classification":
        labels = _labels(found.get("labels"))
        add("confusion", "confusion", lambda part: _confusion(part, labels, lang))
        add(
            "per_class",
            "per_class",
            lambda part: _per_class(part, labels, found.get("per_class_truncated")),
        )
        if labels is not None and len(labels) == 2:
            positive = labels[1]
            auc = _number(found.get("auc"))
            view["auc"] = "—" if auc is None or not 0 <= auc <= 1 else f"{auc:.3f}"
            view["positive"] = positive
            curve = diagnostics.MAX_CURVE_POINTS
            add(
                "roc_chart",
                "roc",
                lambda part: _lines(
                    _pairs(part, ("fpr", "tpr"), curve, _unit),
                    i18n.t("model.diag.roc_chart", lang, positive=positive),
                    i18n.t("model.diag.fpr", lang),
                    i18n.t("model.diag.tpr", lang),
                    lang,
                    diagonal=i18n.t("model.diag.chance", lang),
                ),
            )
            add(
                "pr_chart",
                "pr",
                lambda part: _lines(
                    _pairs(part, ("recall", "precision"), curve, _unit),
                    i18n.t("model.diag.pr_chart", lang, positive=positive),
                    i18n.t("model.diag.recall", lang),
                    i18n.t("model.diag.precision", lang),
                    lang,
                ),
            )
            add("calibration_chart", "calibration", lambda part: _calibration(part, positive, lang))
            add(
                "threshold",
                "roc",
                lambda part: _threshold(part, found.get("per_class"), positive, query, lang),
            )
    elif record.task == "regression":
        add("residual_chart", "residuals", lambda part: _residuals(part, lang))
        deciles = None
        if "by_decile" in found:
            try:
                deciles = _deciles(found["by_decile"])
            except _PART_ERRORS:
                partial = True
        add("scatter_chart", "points", lambda part: _scatter(part, deciles, lang))
    if not view.keys() & DIAGNOSTIC_PARTS:
        return None
    rows = found.get("n_rows")
    if type(rows) is int and rows > 0:
        key = "model.diag.sampled" if found.get("sampled") is True else "model.diag.rows"
        view["rows"] = i18n.t(key, lang, n=f"{rows:,}")
    view["partial"] = partial
    return view


# --- the explain tab: the stored explanation and partial dependence -------------------------
#
# The stored explanation (the explain job's payload) is read as untrusted data, like the
# diagnostics: it may have been trimmed to its size cap (fewer importance entries, curves or
# single-row lines), and its names and labels are data. A page view never computes; the
# partial dependence fragment draws a stored curve as it is, and computes any other column
# through ``LiveModels`` (one request at a time, trusted models only).

EXPLAIN_IMPORTANCE = 20  # bars of the contribution importance chart
PICKER_COLUMNS = 500  # columns offered in the partial dependence picker
STORED_OUTPUTS = 20  # outputs a stored curve may have (the explain job keeps at most 20)
STATES = {
    JobStatus.QUEUED: "queued",
    JobStatus.RUNNING: "running",
    JobStatus.FAILED: "failed",
    JobStatus.CANCELLED: "cancelled",
}


def _scalar(value) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _rows_of(value, width: int, check) -> list[list]:
    """A stored matrix: a list of lists of ``width`` values, each passed through ``check``."""
    if not isinstance(value, list):
        raise _Unreadable
    rows = []
    for row in value:
        if not isinstance(row, list) or len(row) != width:
            raise _Unreadable
        rows.append([check(v) for v in row])
    return rows


def _stored_curve(entry, probabilities: bool) -> dict:
    """One stored partial dependence curve, checked: ``column``, ``kind``, ``grid`` (1 to 20
    points), ``outputs`` (the kept classes), ``average[point][output]``, ``ice_output`` and
    ``ice[row][point]`` (single rows, for ``outputs[ice_output]``) and ``n_rows``. A
    classifier's values are probabilities, in [0, 1] (they are shown in percent)."""
    value = _unit if probabilities else _finite
    if not isinstance(entry, dict) or not isinstance(entry.get("column"), str):
        raise _Unreadable
    kind, grid, outputs = entry.get("kind"), entry.get("grid"), entry.get("outputs")
    if kind not in ("numeric", "datetime", "category"):
        raise _Unreadable
    if not isinstance(grid, list) or not 1 <= len(grid) <= engine_explain.PD_GRID:
        raise _Unreadable
    if kind == "numeric":  # drawn on a value axis
        if any(isinstance(v, bool) for v in grid):
            raise _Unreadable
        grid = [_finite(v) for v in grid]
    elif not all(_scalar(v) for v in grid):
        raise _Unreadable
    if not isinstance(outputs, list) or not 1 <= len(outputs) <= STORED_OUTPUTS:
        raise _Unreadable
    if not all(_scalar(v) for v in outputs):
        raise _Unreadable
    ice_output = entry.get("ice_output")
    if type(ice_output) is not int or not 0 <= ice_output < len(outputs):
        raise _Unreadable
    average = _rows_of(entry.get("average"), len(outputs), value)
    if len(average) != len(grid):
        raise _Unreadable
    ice = _rows_of(entry.get("ice", []), len(grid), value)[: engine_explain.ICE_ROWS]
    rows = entry.get("n_rows")
    return {
        "column": entry["column"],
        "kind": kind,
        "grid": grid,
        "outputs": outputs,
        "average": average,
        "ice_output": ice_output,
        "ice": ice,
        "n_rows": rows if type(rows) is int and rows > 0 else None,
    }


def _stored(record: ModelRecord, payload: dict) -> tuple[list, dict, bool]:
    """``(importance, curves, partial)`` of a stored payload: the ``(column, share)`` entries
    by share, the readable curves of the model's own columns by column, and whether anything
    stored was left out."""
    columns = model_columns(record)
    probabilities = record.task == "classification"
    importance, partial = contribution_shares(payload)
    curves = {}
    found = payload.get("partial_dependence")
    known = set(columns)
    for entry in found if isinstance(found, list) else []:
        try:
            curve = _stored_curve(entry, probabilities)
        except _PART_ERRORS:
            partial = True
            continue
        if curve["column"] in known:
            curves.setdefault(curve["column"], curve)
    if found is not None and not isinstance(found, list):
        partial = True
    return importance, curves, partial


def _grid_text(value, lang: str) -> str:
    if value is None:
        return i18n.t("explain.pd.missing", lang)
    if isinstance(value, float):
        return f"{value:,.0f}" if abs(value) >= 1e4 else f"{value:.4g}"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    text = str(value)
    return text if len(text) <= LABEL_CHARS else text[: LABEL_CHARS - 1] + "…"


def _pd_chart(record: ModelRecord, curve: dict, output: int, lang: str) -> dict:
    """The ``lines`` chart of one output's average curve, with the single rows' faint lines
    when they are of that output. Classification is shown in percent."""
    labels = [_grid_text(v, lang) for v in curve["grid"]]
    numeric = curve["kind"] == "numeric"
    xs = curve["grid"] if numeric else list(range(len(labels)))
    scale = 100 if record.task == "classification" else 1
    label = _grid_text(curve["outputs"][output], lang)
    ys = [round(row[output] * scale, 4) for row in curve["average"]]
    series = [
        {
            "name": i18n.t("explain.pd.average", lang),
            "points": [[x, y] for x, y in zip(xs, ys, strict=True)],
        }
    ]
    if output == curve["ice_output"]:
        series += [
            {
                "name": i18n.t("explain.pd.row", lang),
                "points": [[x, round(y * scale, 4)] for x, y in zip(xs, row, strict=True)],
                "faint": True,
                "solid": True,
            }
            for row in curve["ice"]
        ]
    y_name = (
        i18n.t("explain.pd.y_class", lang, label=label)
        if record.task == "classification"
        else i18n.t("explain.pd.y_value", lang, target=record.target)
    )
    return {
        "type": "lines",
        "x_type": "value" if numeric else "category",
        "categories": None if numeric else labels,
        "series": series,
        "labels": labels,
        "values": ys,
        "label": i18n.t("explain.pd.chart", lang, column=curve["column"], y=y_name),
        "x_name": curve["column"],
        "y_name": y_name,
    }


def _retrain_choices(conn, record: ModelRecord) -> dict:
    """The train datasets holding the column the model predicts, and the one the form starts
    on: the newest the model was not trained on."""
    datasets = [
        d
        for d in projects.list_datasets(conn, record.project_id)
        if d.type == DatasetType.TRAIN and record.target in {name for name, _ in d.schema}
    ]
    others = [d.id for d in datasets if d.id != record.dataset_id]
    return {"train_datasets": datasets, "retrain_on": others[-1] if others else record.dataset_id}


def _training_data(conn, record: ModelRecord):
    """The model's training dataset when it is still there, with the model's columns."""
    if record.dataset_id is None:
        return None
    try:
        dataset = projects.get_dataset(conn, record.dataset_id)
    except DatasetNotFound:
        return None
    present = {name for name, _ in dataset.schema}
    if dataset.project_id != record.project_id or not set(model_columns(record)) <= present:
        return None
    return dataset


def _live_curve(request: Request, conn, record: ModelRecord, column: str, output) -> dict:
    """The partial dependence of ``column`` computed now on up to ``PD_ROWS`` rows of the
    training data, in the stored curves' form (same order of steps as the API)."""
    live = request.app.state.live_models
    with refusals():
        live.check(record)
        dataset = _training_data(conn, record)
        if dataset is None:
            raise Refused("explain.no_dataset")
        with live.use(record) as model:
            rows = engine_explain.pd_rows(model, engine_explain.PD_ROWS, engine_explain.PD_GRID)
            try:
                background = ingest.read_dataset_spread(
                    request.app.state.storage,
                    dataset,
                    rows,
                    model_columns(record),
                    per_group=rows,
                )
            except KeyError:  # storage: the file is gone (its message would name the key)
                raise Refused("explain.no_dataset") from None
            check_inputs(model, background)
            outputs = len(engine_explain.explained_outputs(model))
            curve = engine_explain.partial_dependence(
                model,
                background,
                column,
                max_rows=rows,
                class_index=output if output is not None and output < outputs else None,
            )
    return {
        "column": curve.column,
        "kind": curve.kind,
        "grid": [diagnostics._label(v) for v in curve.grid],
        "outputs": [diagnostics._label(v) for v in curve.outputs],
        "average": curve.average.tolist(),
        "ice_output": curve.ice_output,
        "ice": curve.ice.tolist(),
        "n_rows": curve.n_rows,
        "dataset": dataset.name,
    }


def _pd_view(
    request: Request, conn, record: ModelRecord, curves: dict, column: str, output, lang: str
) -> dict:
    """What the partial dependence fragment shows for ``column``: a stored curve as it is,
    else one computed now; or a ``message`` saying why there is none."""
    url = f"/projects/{record.project_id}/models/{record.id}/explain/pd"
    view = {"url": url, "column": column}
    if not column:
        return view | {"message": "explain.pd.pick"}
    if column not in model_columns(record):
        return view | {"message": "explain.pd.unknown"}
    curve = curves.get(column)
    source = "stored"
    if curve is None:
        try:
            curve = _live_curve(request, conn, record, column, output)
        except Refused as e:
            return view | {"message": e.key, "detail": e.detail}
        source = "live"
    k = len(curve["outputs"])
    chosen = output if output is not None and output < k else curve["ice_output"]
    return view | {
        "chart": _pd_chart(record, curve, chosen, lang),
        "outputs": [_grid_text(v, lang) for v in curve["outputs"]] if k > 1 else None,
        "output": chosen,
        "ice_label": _grid_text(curve["outputs"][curve["ice_output"]], lang),
        "no_ice": chosen != curve["ice_output"] and bool(curve["ice"]),
        "source": source,
        "n_rows": curve["n_rows"],
        "dataset": curve.get("dataset"),
    }


def _output_param(text: str | None) -> int | None:
    """The ``class`` parameter: an output index, else None."""
    if text is None or not text.isascii() or not text.isdigit() or len(text) > 6:
        return None
    return int(text)


def _datasets_for(conn, record: ModelRecord) -> list[dict]:
    """The recompute choices: the project's datasets holding every model column, the model's
    own training data first (as ``""``, the training data the job resolves itself)."""
    needed = set(model_columns(record))
    if not needed:
        return []
    choices = []
    for dataset in projects.list_datasets(conn, record.project_id)[::-1]:  # newest first
        if not needed <= {name for name, _ in dataset.schema}:
            continue
        own = dataset.id == record.dataset_id
        entry = {"value": "" if own else str(dataset.id), "name": dataset.name, "own": own}
        choices.insert(0, entry) if own else choices.append(entry)
    return choices


def _explain_view(request: Request, conn, ctx: Ctx, record: ModelRecord, lang: str) -> dict:
    """The Explain tab: the latest explain job's state, the stored explanation (importance
    and the first stored curve), the column picker and, for writers, the recompute form."""
    stored = explanations.get_explanation(conn, record.id)
    job = explanations.latest_explain_job(conn, record.id)
    columns = model_columns(record)
    importance, curves, partial = [], {}, False
    if stored is not None:
        importance, curves, partial = _stored(record, stored.payload)
    chart = None
    if importance:
        shown = importance[:EXPLAIN_IMPORTANCE]
        chart = _chart(
            "hbar",
            [name for name, _ in shown],
            [round(share * 100, 2) for _, share in shown],
            i18n.t("explain.importance_chart", lang, n=len(shown)),
            i18n.t("explain.importance_share", lang),
            "",
        )
    message = None
    if job is not None and job.status == JobStatus.FAILED:
        message = job_out(job, admin=ctx.admin)["message"]
        message = message if ctx.admin else redact(message or "")
    computed = None
    if stored is not None:
        dataset = None
        if stored.dataset_id is not None:
            try:
                dataset = projects.get_dataset(conn, stored.dataset_id).name
            except DatasetNotFound:
                pass
        rows = stored.payload.get("n_rows")
        computed = {
            "time": stored.created_at,
            "rows": f"{rows:,}" if type(rows) is int and rows >= 0 else "—",
            "dataset": dataset,
        }
    first = next(iter(curves), "")
    ready = list(curves)
    rest = [c for c in columns if c not in curves]
    return {
        "state": STATES.get(job.status) if job is not None else None,
        "job": job,
        "message": message,
        "stored": stored is not None,
        "computed": computed,
        "partial": partial,
        "chart": chart,
        "picker": ([(c, True) for c in ready] + [(c, False) for c in rest])[:PICKER_COLUMNS],
        "pd": _pd_view(request, conn, record, curves, first, None, lang),
        "datasets": _datasets_for(conn, record) if ctx.can_write else [],
    }


def _explain_tab(request: Request, conn, ctx: Ctx, record: ModelRecord, lang: str) -> dict:
    """``_explain_view``, or a note when it fails: the rest of the model page never does."""
    try:
        return _explain_view(request, conn, ctx, record, lang)
    except Exception:
        log.exception("the explain tab of model %s could not be shown", record.id)
        return {"unavailable": True, "picker": [], "datasets": []}


@router.get("/projects/{pid}/models/{mid}/explain/pd")
def explain_pd(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    """The partial dependence fragment for ``column`` (and ``class``, an output index)."""
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    lang = language(request)
    column = request.query_params.get("column", "")
    try:
        stored = explanations.get_explanation(conn, record.id)
        curves = {} if stored is None else _stored(record, stored.payload)[1]
        output = _output_param(request.query_params.get("class"))
        pd_view = _pd_view(request, conn, record, curves, column, output, lang)
    except Exception:  # a message HTMX swaps in, never an error it leaves unswapped
        log.exception("the partial dependence of model %s could not be shown", record.id)
        pd_view = {"url": request.url.path, "column": column, "message": "explain.failed"}
    return render(request, "_pd.html", ctx.auth, ctx=ctx, pd=pd_view, announce=True)


@router.post("/projects/{pid}/models/{mid}/explain")
def recompute_explanation(
    request: Request, conn: Conn, pid: str, mid: str, form: Posted
) -> Response:
    """Queue the explain job on the chosen dataset (``""``: the training data)."""
    same_site(request)
    if form is None:
        raise UiError(400, "error.form")
    ctx = action(request, conn, pid, _text(form, "csrf_token"))
    record = model_in(conn, ctx, mid)
    chosen = _text(form, "dataset_id")
    dataset_id = None if chosen == "" else dataset_in(conn, ctx, chosen).id
    try:
        explanations.submit_explain(conn, ctx.auth.user, pid, record.id, dataset_id)
    except ValueError as e:  # no training data, or the dataset lacks the model's columns
        return _model_view(request, conn, ctx, record, "explain", 422, redact(str(e)))
    return RedirectResponse(f"/projects/{pid}/models/{record.id}?tab=explain", 303)


TABS = ("overview", "leaderboard", "importance", "explain", "history", "metrics")


@router.post("/projects/{pid}/models/{mid}/alias")
def name_model(request: Request, conn: Conn, pid: str, mid: str, form: Posted) -> Response:
    ctx = action(request, conn, pid, _text(form, "csrf_token"))
    record = model_in(conn, ctx, mid)
    try:
        aliases.set_alias(conn, ctx.auth.user, pid, _text(form, "alias").strip(), record.id)
    except ValueError:
        raise UiError(422, "names.error.alias") from None
    return RedirectResponse(f"/projects/{pid}/models/{record.id}", 303)


@router.post("/projects/{pid}/models/{mid}/details")
def describe_model(request: Request, conn: Conn, pid: str, mid: str, form: Posted) -> Response:
    ctx = action(request, conn, pid, _text(form, "csrf_token"))
    record = model_in(conn, ctx, mid)
    try:
        models.update_model(
            conn,
            ctx.auth.user,
            record.id,
            name=_text(form, "name"),
            description=area(form, "description"),
        )
    except ValueError:
        raise UiError(422, "names.error.details") from None
    return RedirectResponse(f"/projects/{pid}/models/{record.id}", 303)


@router.post("/projects/{pid}/models/{mid}/retrain")
def retrain_model(request: Request, conn: Conn, pid: str, mid: str, form: Posted) -> Response:
    ctx = action(request, conn, pid, _text(form, "csrf_token"))
    record = model_in(conn, ctx, mid)
    dataset = dataset_in(conn, ctx, _text(form, "train_dataset_id"))
    try:
        job = models.submit_retrain(
            conn, request.app.state.storage, ctx.auth.user, record.id, dataset.id
        )
    except ValueError:  # a ConfigError or a target the engine refuses
        raise UiError(422, "retrain.error") from None
    except DatasetNotFound:  # its file is gone
        raise UiError(404, "error.not_found") from None
    return RedirectResponse(f"/projects/{pid}/jobs/{job.id}", 303)


@router.post("/projects/{pid}/model-aliases/{name}/{change}")
def change_alias(
    request: Request, conn: Conn, pid: str, name: str, change: str, form: Posted
) -> Response:
    """Take a name away from a model, or give it back to the one it left."""
    ctx = action(request, conn, pid, _text(form, "csrf_token"))
    record = model_in(conn, ctx, _text(form, "model"))
    changes = {"revert": aliases.revert_alias, "delete": aliases.delete_alias}
    if change not in changes:
        raise UiError(404, "error.not_found")
    try:
        changes[change](conn, ctx.auth.user, pid, name)
    except (aliases.AliasNotFound, aliases.NoPreviousModel):
        raise UiError(409, "names.error.gone") from None
    return RedirectResponse(f"/projects/{pid}/models/{record.id}", 303)


# --- two models side by side --------------------------------------------------------------


def _metric_rows(a: ModelRecord, b: ModelRecord) -> list[dict]:
    """Each score either model reports: both values, which is better and the change (b - a)."""
    found = [r.metrics if isinstance(r.metrics, dict) else {} for r in (a, b)]
    rows = []
    for name in dict.fromkeys(str(n) for part in found for n in part):
        if name.startswith("auc_class["):  # of each class by position: no name to show
            continue
        first, second = (_number(part.get(name)) for part in found)
        metric = engine_metrics.REGISTRY.get(name)
        better = change = None
        if first is not None and second is not None:
            diff = second - first
            change = f"{diff:+.6g}" if diff else "0"
            if diff and metric is not None:
                better = "b" if (diff > 0) == metric.higher_is_better else "a"
        rows.append(
            {
                "name": name,
                "known": metric is not None,
                "a": first,
                "b": second,
                "better": better,
                "change": change,
            }
        )
    return rows


def _differences(a: ModelRecord, b: ModelRecord) -> list[dict]:
    first, second = dict(_config(a)), dict(_config(b))
    empty = ("—", None)  # what a setting a model lacks and one it leaves empty both show
    return [
        {"name": name, "a": first.get(name), "b": second.get(name)}
        for name in TrainConfig.__dataclass_fields__
        if first.get(name, empty) != second.get(name, empty)
    ]


def _dataset_name(conn, record: ModelRecord) -> str | None:
    if record.dataset_id is None:
        return None
    try:
        return projects.get_dataset(conn, record.dataset_id).name
    except DatasetNotFound:
        return None


@router.get("/projects/{pid}/models/compare")
def compare_models(request: Request, conn: Conn, pid: str) -> Response:
    ctx = page(request, conn, pid)
    choices = models.list_models_brief(conn, pid)
    asked = [request.query_params.get(k) for k in ("a", "b")]
    sides = None
    if all(asked):
        a, b = (model_in(conn, ctx, mid) for mid in asked)
        if a.id != b.id:
            sides = (a, b)
    comparison = {}
    if sides:
        a, b = sides
        columns = [model_columns(r) for r in sides]
        comparison = {
            "sides": [{"record": r, "dataset": _dataset_name(conn, r)} for r in sides],
            "other_task": a.task != b.task,
            "other_target": a.target != b.target,
            # equal fingerprints are the same data; a missing dataset id says nothing
            "other_data": sorted(a.extra_dataset_ids) != sorted(b.extra_dataset_ids)
            or (
                not (a.dataset_digest and a.dataset_digest == b.dataset_digest)
                and (a.dataset_id is None or a.dataset_id != b.dataset_id)
            ),
            "metric_rows": _metric_rows(a, b) if (a.task, a.target) == (b.task, b.target) else [],
            "differences": _differences(a, b),
            "columns": [
                (name, name in columns[0], name in columns[1])
                for name in dict.fromkeys(columns[0] + columns[1])
                if (name in columns[0]) != (name in columns[1])
            ],
        }
    # the newest two until the user picks
    defaults = [str(r.id) for r in choices[1::-1]] if len(choices) > 1 else ["", ""]
    chosen = (
        [str(r.id) for r in sides]
        if sides
        else [a or d for a, d in zip(asked, defaults, strict=True)]
    )
    return _view(
        request,
        "compare.html",
        ctx,
        choices=choices,
        chosen=chosen,
        same=all(asked) and not sides,
        here=f"/projects/{pid}/models/compare"
        + (f"?a={sides[0].id}&b={sides[1].id}" if sides else ""),
        **comparison,
    )


@router.get("/projects/{pid}/models/{mid}")
def model_page(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    tab = request.query_params.get("tab")
    return _model_view(request, conn, ctx, record, tab if tab in TABS else "overview")


def _model_view(
    request: Request,
    conn,
    ctx: Ctx,
    record: ModelRecord,
    tab: str,
    status: int = 200,
    explain_error: str | None = None,
) -> Response:
    lang = language(request)
    rating = _ratings(request, conn, [record])[record.id]
    baseline = _baseline(request, conn, record)
    elapsed = dataset = None
    if record.job_id is not None:
        try:
            elapsed = (store.get_job(conn, record.job_id).result or {}).get("elapsed")
        except KeyError:  # the job was deleted
            pass
    if record.dataset_id is not None:
        try:
            dataset = projects.get_dataset(conn, record.dataset_id)
        except DatasetNotFound:
            pass
    importance = record.importance if isinstance(record.importance, dict) else {}
    ranked = sorted(
        ((str(k), _share(v)) for k, v in importance.items()),  # shown in percent
        key=lambda kv: (-kv[1], kv[0]),
    )[:IMPORTANCE_ROWS]
    importance_chart = None
    if ranked:
        importance_chart = _chart(
            "hbar",
            [name for name, _ in ranked],
            [round(value * 100, 2) for _, value in ranked],
            i18n.t("model.importance.chart", lang, n=len(ranked)),
            i18n.t("model.importance.share", lang),
            "",
        )
    try:
        bundle = serving_bundle_of(request, record)
    except (BundleError, ModelNotFound):  # an unsafe image name, or the manifest is gone
        bundle = None
    metric_rows = [
        (str(name), _number(value))
        for name, value in (record.metrics if isinstance(record.metrics, dict) else {}).items()
        if not str(name).startswith("auc_class[")  # of each class by position: no name to show
    ]
    return _view(
        request,
        "model.html",
        ctx,
        record=record,
        tab=tab,
        names=[a for a in aliases.list_aliases(conn, ctx.project.id) if a.model_id == record.id],
        **_retrain_choices(conn, record),
        rating=rating,
        sentence=_score_sentence(record, rating, baseline),
        elapsed=_clock(elapsed) if isinstance(elapsed, int | float) else None,
        dataset=dataset,
        config=_config(record),
        leaderboard=_leaderboard(record),
        sort_metric=_sort_metric(record),
        n_trials=len(record.trials) if isinstance(record.trials, list) else 0,
        history=_history(record, lang),
        importance=ranked,
        importance_chart=importance_chart,
        metric_rows=metric_rows,
        known_metrics=engine_metrics.REGISTRY,
        diagnostics=_diagnostics_view(record, lang, request.query_params),
        diagnostics_stored=record.diagnostics is not None,
        explain=_explain_tab(request, conn, ctx, record, lang),
        explain_error=explain_error,
        bundle=bundle,
        status=status,
        # the language switch returns to the tab, never to a POST-only path
        here=f"/projects/{ctx.project.id}/models/{record.id}?tab={tab}",
    )


@router.get("/projects/{pid}/models/{mid}/export/mlflow")
def export_mlflow_model(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    try:
        return mlflow_response(request, record)
    except NotExportable:
        raise UiError(409, "models.error.export_mlflow") from None
    except UntrustedArtifactError:
        raise UiError(409, "models.error.export_unverified") from None
    except ModelNotFound:
        raise UiError(404, "models.error.export") from None


@router.get("/projects/{pid}/models/{mid}/export")
def export_model(request: Request, conn: Conn, pid: str, mid: str) -> Response:
    """The model as an export zip, as the API sends it; a model whose files are gone is a
    clean error page, never a cut download."""
    ctx = page(request, conn, pid)
    record = model_in(conn, ctx, mid)
    try:
        return export_response(request, record)
    except ModelNotFound:
        raise UiError(404, "models.error.export") from None


@router.post("/projects/{pid}/models/{mid}/delete")
def delete_model(request: Request, conn: Conn, pid: str, mid: str, form: Posted) -> Response:
    ctx = action(request, conn, pid, _text(form, "csrf_token"))
    record = model_in(conn, ctx, mid)
    models.delete_model(conn, request.app.state.storage, record.id)
    return RedirectResponse(f"/projects/{pid}/models", 303)
