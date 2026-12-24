"""The built-in assistant tools (spec section 9): read schema, statistics and results, or
propose a training configuration. None of them writes anything or starts a job.

Privacy matrix, ``ToolContext.allow_samples``: ``True`` for the assistant, which sends example
values to the configured model, ``False`` for MCP, which never gets them:

=====================  ====================================  ================================
what                    False (MCP)                           True (assistant)
=====================  ====================================  ================================
category top values     removed (``top_values_hidden``)        up to 10, each cut to 50 chars
class labels            only ``n_classes``                     up to 50, each cut to 50 chars
diagnostics labels      only ``n_classes`` (``labels_hidden``) up to 50, each cut to 50 chars
regression points       removed (``points_hidden``)            up to 200 pairs
PD category levels      positions (``grid_hidden``)            each cut to 50 chars
PD numeric/time grids   kept (quantile points, like stats)     kept
PD class outputs        only ``n_outputs`` (``outputs_hidden``) each cut to 50 chars
event/job messages      removed (kind/family/exception kept)   kept, cut to 200 chars
numeric statistics      kept (min, max, quantiles are stats)   kept
names                   cleaned (``clean_text``)               cleaned
=====================  ====================================  ================================

Fields that do not apply to a column (no statistics for text, no outlier rate for anything but
numeric columns, no top values for numbers) are omitted rather than null.

Stored diagnostics and explanations are read as untrusted: an import checks little of their
inside. Each part is rebuilt from the fields it should have, numbers where numbers belong
(anything else becomes null), lists cut to the engine's own caps. These tools only read what
training and the explain job stored; none of them loads a model or computes anything.
"""

import dataclasses
import itertools
import math
import re
import time
from collections.abc import Callable
from datetime import datetime

import numpy as np
import pandas as pd

from fione.auth.roles import ProjectAccess, Role, can_access_project, project_access
from fione.data.frames import (
    ID_WORD,
    is_counter_name,
    is_day_first,
    is_time_counter,
    parse_datetimes,
)
from fione.data.profile import (
    DETERMINES,
    IDENTICAL,
    PREDICTS_ALONE,
    SCORE_REASONS,
    ColumnProfile,
    DatasetProfile,
    LeakCheck,
    exact_suspects,
    forecast_leaks,
    leak_check,
    leak_code,
    profile_dataset,
)
from fione.engine import diagnostics as diag
from fione.engine import metrics
from fione.engine.automl import FEATURE_MAX_COLUMNS, _event_flags, _time_values
from fione.engine.config import ConfigError, TrainConfig
from fione.engine.explain import PD_GRID
from fione.engine.prep import (
    MAX_PROSE,
    _sorted_labels,
    infer_task,
    integer_date_format,
    too_many_classes,
    validate_target,
)
from fione.engine.search import make_time_folds
from fione.jobs import store
from fione.jobs.store import JobStatus
from fione.models import explanations
from fione.models import service as models
from fione.modules.registry import MAX_OUTPUT_CELLS, redact
from fione.predict.shift import SHIFT_AUC, SHIFT_MAX_COLUMNS, sample_of, separation
from fione.projects import ingest
from fione.projects import service as projects
from fione.projects.service import Dataset, DatasetNotFound, DatasetType
from fione.tools import link_names
from fione.tools.registry import Tool, ToolContext, ToolError, clean_text, fits, register

_MAX_COLUMNS = 200  # columns a dataset description lists
_PROPOSE_MAX_COLUMNS = FEATURE_MAX_COLUMNS  # columns a training proposal examines
# ids are always listed in a proposal's config, which is never cut; columns of one value, which
# training leaves out itself, only while the list stays this long
_MAX_IGNORED_LISTED = 200
# Said in a result, where the model is looking when it chooses its next call: a small model asked
# for a proposal otherwise answers in text far more often than it calls the tool.
_NEXT_AFTER_DESCRIBE = (
    "If the user asked for a training suggestion, call propose_training_config now with this"
    " dataset_id and the target column."
)
_NEXT_TO_TRAIN = (
    "If the user asked for a training suggestion, call describe_dataset on the dataset with the"
    " column to predict first."
)
_NEXT_TO_JOIN = (
    "If the user named two datasets to join, call propose_join with the key of their link."
    " To answer how the datasets should be combined, call propose_first_join now (target: the"
    " column the user wants to predict, if they said which): the user then sees the join as a"
    " card they can confirm. Do not describe the join in text first. "
)
_OVERVIEW_GAPS = 20  # columns named in an overview as the ones with the most missing values
_SAMPLE_ROWS = 200_000
# a proposal reads about as many cells as a description of 200 columns does: fewer rows of a
# wider table (8,000 rows at the most columns it examines)
_PROPOSE_CELLS = _SAMPLE_ROWS * _MAX_COLUMNS
_TOP_CORRELATIONS = 10
_TOP_VALUES = 10
_VALUE_CHARS = 50
_MAX_CLASS_LABELS = 50
_MAX_IMPORTANCE = 30
_MAX_POINTS = 200  # regression (actual, predicted) pairs, with allow_samples
_MAX_OUTPUTS = 20  # the explain job keeps at most 20 classes per curve
_MESSAGE_CHARS = 200
_RATIONALE_CHARS = 500
_EVENT_DEPTH = 3
_EVENT_LIST = 20
_MAX_PROJECTS = 50  # listed at most; the size cap may cut more
_MAX_DATASETS = 200
_MAX_MODELS = 200

# Event strings that are engine vocabulary rather than user data.
_EVENT_ENUMS = frozenset(
    {
        "kind",
        "family",
        "exception",
        "state",
        "task",
        "sort_metric",
        "stopping_metric",
        "stop_reason",
        "best_single",
        "model",
    }
)
_EVENT_TEXT = frozenset({"message", "error"})  # free text: only with allow_samples
_EVENT_SETTINGS = frozenset({"params", "best_params", "config"})  # hyperparameters and settings
# The names those settings may have: TrainConfig's fields and the families' hyperparameters.
# Any other key (say a class_weight keyed by label) could carry a cell value and is dropped.
_SETTING_KEYS = frozenset(
    {f.name for f in dataclasses.fields(TrainConfig)}
    | {
        "learning_rate",
        "num_leaves",
        "min_child_samples",
        "colsample_bytree",
        "subsample",
        "reg_lambda",
        "max_depth",
        "min_child_weight",
        "depth",
        "l2_leaf_reg",
        "max_features",
        "min_samples_leaf",
        "n_estimators",
        "iterations",
        "criterion",
        "boosting_type",
        "tweedie_variance_power",
    }
)
_DROP = object()


def _r(x):
    """``x`` to six significant digits: statistics need no more, and the result stays small."""
    return None if x is None else float(f"{x:.6g}")


def _authorize(ctx: ToolContext, project_id: str | None) -> None:
    """Raise ``PermissionError``/``ProjectNotFound`` unless the user may read the project; a
    job without a project is for admins only. With ``ctx.project_id`` set, any other project,
    and a job without one, is refused whoever asks."""
    if ctx.project_id is not None and project_id != ctx.project_id:
        raise PermissionError("outside the project of this conversation")
    if project_id is None:
        if ctx.user.role != Role.ADMIN:
            raise PermissionError("admin only")
        return
    projects.require_project(ctx.conn, project_id)
    if not can_access_project(ctx.conn, ctx.user, project_id, "read"):
        raise PermissionError("no read access")


def _dataset(ctx: ToolContext, dataset_id: int) -> Dataset:
    dataset = projects.get_dataset(ctx.conn, dataset_id)
    _authorize(ctx, dataset.project_id)
    return dataset


def _resolve_column(names: list[str], given: str, where: str = "dataset") -> str:
    """The schema column called ``given``, or the only one whose cleaned name is ``given``
    (the model sees cleaned names)."""
    if given in names:
        return given
    if (line := ingest.one_line(given)) in names:
        return line
    matches = [n for n in names if clean_text(n) == given]
    if len(matches) != 1:
        raise ToolError(f"column not found in the {where}")
    return matches[0]


def _dataset_block(dataset: Dataset) -> dict:
    return {
        "id": dataset.id,
        "name": clean_text(dataset.name),
        "type": dataset.type.value,
        "n_rows": dataset.n_rows,
        "n_cols": dataset.n_cols,
    }


_LINK_COLUMNS = 20  # column names listed for each dataset of find_table_links


def _linked_dataset(dataset: Dataset, listed: int) -> dict:
    """The dataset block with its first ``listed`` column names, so the model can tell which
    table holds the column to predict and what each one is about."""
    block = _dataset_block(dataset)
    if listed:
        block["columns"] = [clean_text(name) for name, _ in dataset.schema[:listed]]
        if dataset.n_cols > listed:
            block["n_more_columns"] = dataset.n_cols - listed
    return block


def _column_entry(col: ColumnProfile, allow_samples: bool) -> dict:
    entry = {
        "name": clean_text(col.name),
        "kind": col.kind,
        "missing_rate": _r(col.missing_rate),
        "n_unique": col.n_unique,
    }
    if col.stats is not None:
        entry["stats"] = {k: _r(v) for k, v in col.stats.items()}
    if col.histogram is not None:
        entry["histogram_bins"] = len(col.histogram)
    if col.kind == "numeric" and col.outlier_rate is not None:
        # an integer-coded categorical has an IQR-based rate too, but it means nothing there
        entry["outlier_rate"] = _r(col.outlier_rate)
    if col.top_values is not None:
        if allow_samples:
            entry["top_values"] = [
                [clean_text(value, _VALUE_CHARS), count] for value, count in col.top_values
            ][:_TOP_VALUES]
        else:
            entry["top_values"] = None
            entry["top_values_hidden"] = True
    return entry


# --- describe_dataset / get_column_stats ---------------------------------


def _is_plain(name: str) -> bool:
    """Whether ``name`` has no control characters or odd whitespace (its length is not judged)."""
    return clean_text(name, max_len=len(name) + 1) == name


def _describe_dataset(ctx: ToolContext, args: dict) -> dict:
    dataset = _dataset(ctx, args["dataset_id"])
    names = [name for name, _ in dataset.schema]
    target = _resolve_column(names, args["target"]) if "target" in args else None
    shown = names[:_MAX_COLUMNS]
    read = shown + [target] if target is not None and target not in shown else shown
    frame = ingest.read_dataset_runs(ctx.storage, dataset, _SAMPLE_ROWS, read)
    profile = profile_dataset(frame, target, sample_rows=_SAMPLE_ROWS, derived=False)
    known = None if target is None else store.forecast_known(ctx.conn, dataset.id, target)
    result = {
        "dataset": _dataset_block(dataset),
        "profile_rows": len(frame),
        "columns": [
            _column_entry(col, ctx.allow_samples) for col in profile.columns if col.name in shown
        ],
        "correlations": [
            {"a": clean_text(a), "b": clean_text(b), "r": _r(r)}
            for a, b, r in profile.correlations[:_TOP_CORRELATIONS]
        ],
        "leak_suspects": [
            {
                "column": clean_text(s.column),
                "reason": clean_text(s.reason),
                "score": _r(s.score),
                "kind": "score" if s.reason in SCORE_REASONS else "exact",
            }
            for s in forecast_leaks(profile.leak_suspects, known)
        ],
        "leak_check_partial": profile.leak_partial,
    }
    listed = len(result["columns"])
    result["n_columns_listed"] = listed
    if len(names) > listed:  # past the first 200 columns
        result["n_more_columns"] = len(names) - listed
        result["truncated"] = True
        result["truncated_lists"] = ["columns"]
    if target is not None:
        result["next_step"] = _NEXT_AFTER_DESCRIBE
    if not fits(result, ctx.max_result_bytes):
        result = _overview(ctx, result, profile, names, target)
    return result


def _overview(
    ctx: ToolContext, detailed: dict, profile, names: list[str], target: str | None
) -> dict:
    """What a wide dataset gets in place of its columns' statistics, which do not fit the room
    of the request: the names of the columns by kind, the missing rates, the target in full and
    the same correlations and leak suspects. ``get_column_stats`` gives one column's figures."""
    by_kind: dict[str, list[str]] = {}
    for col in profile.columns:
        by_kind.setdefault(col.kind, []).append(clean_text(col.name))
    gaps = sorted((c for c in profile.columns if c.missing_rate > 0), key=lambda c: -c.missing_rate)
    result = {
        "dataset": detailed["dataset"],
        "profile_rows": detailed["profile_rows"],
        "overview": "columns are listed by kind without statistics; use get_column_stats for one",
        "columns_by_kind": by_kind,
        "n_columns_with_missing_values": len(gaps),
        "most_missing": {clean_text(c.name): _r(c.missing_rate) for c in gaps[:_OVERVIEW_GAPS]},
        "correlations": detailed["correlations"],
        "leak_suspects": detailed["leak_suspects"],
        "leak_check_partial": detailed["leak_check_partial"],
    }
    if target is not None:
        entry = next((c for c in profile.columns if c.name == target), None)
        if entry is not None:
            result["target"] = _column_entry(entry, ctx.allow_samples)
    if "next_step" in detailed:
        result["next_step"] = detailed["next_step"]
    while True:
        listed = sum(len(v) for v in by_kind.values())
        result["n_columns_listed"] = listed
        if listed < len(names):
            result["n_more_columns"] = len(names) - listed
            result["truncated"] = True
        if fits(result, ctx.max_result_bytes) or not listed:
            break
        longest = max(by_kind.values(), key=len)
        del longest[len(longest) - max(1, len(longest) // 10) :]
    return result


def _get_column_stats(ctx: ToolContext, args: dict) -> dict:
    dataset = _dataset(ctx, args["dataset_id"])
    column = _resolve_column([name for name, _ in dataset.schema], args["column"])
    frame = ingest.read_dataset_runs(ctx.storage, dataset, _SAMPLE_ROWS, [column])
    col = profile_dataset(frame, sample_rows=_SAMPLE_ROWS).columns[0]
    entry = _column_entry(col, ctx.allow_samples)
    if col.histogram is not None:
        entry["histogram"] = [[_r(left), count] for left, count in col.histogram]
    return {"dataset": _dataset_block(dataset), "profile_rows": len(frame), "column": entry}


# --- models ---------------------------------------------------------------


def _model(ctx: ToolContext, model_id: int) -> models.ModelRecord:
    record = models.get_model(ctx.conn, model_id)
    _authorize(ctx, record.project_id)
    return record


def _class_labels(ctx: ToolContext, record: models.ModelRecord) -> list[str] | None:
    """The distinct target values of the dataset the classifier was trained on, if known."""
    if record.task != "classification" or record.dataset_id is None:
        return None
    try:
        dataset = projects.get_dataset(ctx.conn, record.dataset_id)
        if dataset.project_id != record.project_id:
            return None
        target = ingest.read_dataset(ctx.storage, dataset, [record.target])[record.target]
    except (DatasetNotFound, KeyError):  # the dataset or its file is gone
        return None
    return sorted({str(v) for v in target.dropna().unique()})


def _get_leaderboard(ctx: ToolContext, args: dict) -> dict:
    record = _model(ctx, args["model_id"])
    labels = _class_labels(ctx, record)
    result = {
        "model": {
            "id": record.id,
            "name": clean_text(record.name),
            "task": record.task,
            "target": clean_text(record.target),
            "best_model": clean_text(record.best_model),
            "stop_reason": clean_text(record.stop_reason),
            "created_at": record.created_at,
        },
        "leaderboard": [
            {k: clean_text(v) if isinstance(v, str) else v for k, v in row.items()}
            for row in record.leaderboard
        ],
        "metrics": {clean_text(k): v for k, v in record.metrics.items()},
        "n_classes": None if labels is None else len(labels),
    }
    if ctx.allow_samples and labels is not None:
        result["class_labels"] = [clean_text(v, _VALUE_CHARS) for v in labels[:_MAX_CLASS_LABELS]]
        result["class_labels_truncated"] = len(labels) > _MAX_CLASS_LABELS
    return result


def _get_feature_importance(ctx: ToolContext, args: dict) -> dict:
    record = _model(ctx, args["model_id"])
    if args["source"] == "contributions":
        return _contribution_importance(ctx, record)
    ranked = sorted(record.importance.items(), key=lambda kv: (-(kv[1] or 0.0), kv[0]))
    return {
        "model_id": record.id,
        "source": "gain",
        "n_features": len(ranked),
        "importance": [
            {"column": clean_text(column), "importance": _r(value or 0.0)}
            for column, value in ranked[:_MAX_IMPORTANCE]
        ],
    }


# --- stored diagnostics and explanations (untrusted: rebuilt field by field) --------------


def _num(value):
    """``value`` if it is a finite number (never a bool), else None."""
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def _nums(value, limit: int) -> list:
    return [_num(v) for v in value[:limit]] if isinstance(value, list) else []


def _flag(value) -> bool | None:
    return value if type(value) is bool else None


def _rows(value, keys: tuple, limit: int) -> list:
    """The first ``limit`` dicts of ``value``, each with only ``keys``, numbers only."""
    if not isinstance(value, list):
        return []
    return [
        {key: _num(row.get(key)) for key in keys} for row in value[:limit] if isinstance(row, dict)
    ]


def _arrays(value, keys: tuple, limit: int) -> dict | None:
    """``{key: numbers}`` for each of ``keys``, all cut to the shortest stored length (the
    arrays run in parallel), or None when ``value`` is not such a dict."""
    if not isinstance(value, dict) or not all(isinstance(value.get(k), list) for k in keys):
        return None
    n = min(limit, *(len(value[k]) for k in keys))
    return {key: _nums(value[key], n) for key in keys}


def _diagnostics_out(record: models.ModelRecord, allow_samples: bool) -> dict:
    found = record.diagnostics
    out = {"model_id": record.id, "task": record.task, "available": False}
    if not isinstance(found, dict) or type(found.get("version")) is not int:
        return out
    if found["version"] != diag.VERSION:
        return out
    out.update(
        available=True, n_rows=_num(found.get("n_rows")), sampled=_flag(found.get("sampled"))
    )
    parts: dict = {}
    if record.task == "classification":
        labels = found.get("labels")
        labels = labels if isinstance(labels, list) else None
        out["n_classes"] = None if labels is None else len(labels)
        if not allow_samples:
            out["labels_hidden"] = True
        elif labels is not None:
            out["labels"] = [clean_text(v, _VALUE_CHARS) for v in labels[:_MAX_CLASS_LABELS]]
            out["labels_truncated"] = len(labels) > _MAX_CLASS_LABELS
        confusion = found.get("confusion")
        if isinstance(confusion, dict):
            size = diag.MAX_CONFUSION + 1
            matrix = confusion.get("matrix")
            parts["confusion"] = {
                "classes": _nums(confusion.get("classes"), size),
                "matrix": [_nums(row, size) for row in matrix[:size]]
                if isinstance(matrix, list)
                else [],
            }
        keys = ("class", "precision", "recall", "f1", "support")
        parts["per_class"] = _rows(found.get("per_class"), keys, diag.MAX_PER_CLASS)
        parts["per_class_truncated"] = _flag(found.get("per_class_truncated"))
        if "auc" in found:  # binary only; null when the stored value is no number
            out["auc"] = _num(found["auc"])
        curves = {"roc": ("fpr", "tpr", "threshold"), "pr": ("precision", "recall", "threshold")}
        for name, keys in curves.items():
            parts[name] = _arrays(found.get(name), keys, diag.MAX_CURVE_POINTS)
        keys = ("predicted", "observed", "count")
        if "calibration" in found:
            parts["calibration"] = _rows(found["calibration"], keys, diag.CALIBRATION_BINS)
    else:
        residuals = found.get("residuals")
        if isinstance(residuals, dict):
            parts["residuals"] = {
                "edges": _nums(residuals.get("edges"), diag.RESIDUAL_BINS + 1),
                "counts": _nums(residuals.get("counts"), diag.RESIDUAL_BINS),
            }
        keys = ("predicted_mean", "residual_mean", "residual_std", "count")
        parts["by_decile"] = _rows(found.get("by_decile"), keys, diag.DECILES)
        if not allow_samples:
            out["points_hidden"] = True
        else:
            points = _arrays(found.get("points"), ("actual", "predicted"), _MAX_POINTS)
            if points is not None:
                out["points"] = points
                out["points_truncated"] = len(found["points"]["actual"]) > len(points["actual"])
    out.update({k: v for k, v in parts.items() if v is not None})
    return out


def _get_model_diagnostics(ctx: ToolContext, args: dict) -> dict:
    return _diagnostics_out(_model(ctx, args["model_id"]), ctx.allow_samples)


def _explanation_status(ctx: ToolContext, record: models.ModelRecord):
    """``(status, stored explanation)``, by the rule of the API's explanations route."""
    stored = explanations.get_explanation(ctx.conn, record.id)
    job = explanations.latest_explain_job(ctx.conn, record.id)
    active = job is not None and job.status in (JobStatus.QUEUED, JobStatus.RUNNING)
    if stored is not None and not active:
        return "done", stored
    return (job.status.value if job is not None else "none"), stored


def _contribution_importance(ctx: ToolContext, record: models.ModelRecord) -> dict:
    stored = explanations.get_explanation(ctx.conn, record.id)
    entries = stored.payload.get("importance") if stored is not None else None
    if not isinstance(entries, list):
        raise ToolError("contribution importance is not computed yet; run the explain job")
    names = set(explanations.model_columns(record))  # only the model's own columns
    rows = [
        e
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("column"), str) and e["column"] in names
    ]
    rows.sort(key=lambda e: -(_num(e.get("share")) or 0.0))  # stable: stored order on ties
    return {
        "model_id": record.id,
        "source": "contributions",
        "n_features": len(rows),
        "n_rows": _num(stored.payload.get("n_rows")),
        "computed_at": stored.created_at,
        "importance": [
            {
                "column": clean_text(e["column"]),
                "share": _num(e.get("share")),
                "mean_abs": _num(e.get("mean_abs")),
            }
            for e in rows[:_MAX_IMPORTANCE]
        ],
    }


def _iso(value) -> str | None:
    """A stored datetime grid point, re-rendered from its parsed value (never stored text)."""
    try:
        return datetime.fromisoformat(value).isoformat() if isinstance(value, str) else None
    except ValueError:
        return None


def _curve_out(curve: dict, task: str, allow_samples: bool) -> dict:
    kind = curve.get("kind")
    grid = curve.get("grid") if isinstance(curve.get("grid"), list) else []
    grid = grid[:PD_GRID]
    out: dict = {"kind": kind if kind in ("numeric", "datetime", "category") else None}
    if kind == "numeric":
        out["grid"] = [_num(v) for v in grid]
    elif kind == "datetime":
        out["grid"] = [_iso(v) for v in grid]
    elif allow_samples:
        out["grid"] = [None if v is None else clean_text(v, _VALUE_CHARS) for v in grid]
    else:  # a level's position stands for it; the missing point stays null
        out["grid"] = [None if v is None else i for i, v in enumerate(grid)]
        out["grid_hidden"] = True
    outputs = curve.get("outputs") if isinstance(curve.get("outputs"), list) else []
    outputs = outputs[:_MAX_OUTPUTS]
    if task != "classification":  # the target's name
        out["outputs"] = [clean_text(v) for v in outputs]
    elif allow_samples:
        out["outputs"] = [clean_text(v, _VALUE_CHARS) for v in outputs]
    else:
        out["n_outputs"] = len(outputs)
        out["outputs_hidden"] = True
    average = curve.get("average") if isinstance(curve.get("average"), list) else []
    out["average"] = [_nums(row, len(outputs)) for row in average[: len(grid)]]
    out["n_rows"] = _num(curve.get("n_rows"))
    return out


def _get_partial_dependence(ctx: ToolContext, args: dict) -> dict:
    record = _model(ctx, args["model_id"])
    names = explanations.model_columns(record)
    column = _resolve_column(names, args["column"], "model")
    status, stored = _explanation_status(ctx, record)
    out = {"model_id": record.id, "column": clean_text(column), "status": status}
    curves = stored.payload.get("partial_dependence") if stored is not None else None
    curves = [
        c
        for c in (curves if isinstance(curves, list) else [])
        if isinstance(c, dict) and c.get("column") in names
    ]
    curve = next((c for c in curves if c["column"] == column), None)
    if curve is None:
        out["available"] = False
        if stored is not None:
            out["computed_columns"] = sorted({clean_text(c["column"]) for c in curves})
        return out
    out.update(available=True, computed_at=stored.created_at)
    return {**out, **_curve_out(curve, record.task, ctx.allow_samples)}


# --- jobs -----------------------------------------------------------------


def _event_value(key: str, value, etype: str, allow_samples: bool, depth: int, settings: bool):
    """``value`` if it is a number or engine vocabulary (or, in settings, a short string);
    free text only with ``allow_samples``; ``_DROP`` for everything else."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        if settings:
            return clean_text(value)
        if key in _EVENT_ENUMS or (etype == "stopped" and key == "reason"):
            return clean_text(value)
        if allow_samples and key in _EVENT_TEXT:
            return clean_text(redact(value), _MESSAGE_CHARS)
        return _DROP
    if depth >= _EVENT_DEPTH:
        return _DROP
    settings = settings or key in _EVENT_SETTINGS
    if isinstance(value, dict):
        items = (
            (clean_text(k), _event_value(k, v, etype, allow_samples, depth + 1, settings))
            for k, v in value.items()
            # (the keys of the constraints are column names, which the settings show anyway)
            if not settings or allow_samples or k in _SETTING_KEYS or key == "monotone_constraints"
        )
        return {k: v for k, v in items if v is not _DROP}
    if isinstance(value, list):
        items = [
            _event_value(key, v, etype, allow_samples, depth + 1, settings)
            for v in value[:_EVENT_LIST]
        ]
        return [v for v in items if v is not _DROP]
    return _DROP


def _event_data(etype: str, data, allow_samples: bool) -> dict:
    if not isinstance(data, dict):
        return {}
    cleaned = _event_value("", data, etype, allow_samples, 0, False)
    return cleaned if isinstance(cleaned, dict) else {}


def _get_training_events(ctx: ToolContext, args: dict) -> dict:
    job = store.get_job(ctx.conn, args["job_id"])
    _authorize(ctx, job.project_id)
    events = store.events_since(ctx.conn, job.id)
    block = {
        "id": job.id,
        "kind": clean_text(job.kind),
        "status": job.status.value,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }
    if job.message:
        # a failure message can quote the user's data (a class label, a cell)
        block["message"] = (
            clean_text(redact(job.message), _MESSAGE_CHARS) if ctx.allow_samples else None
        )
        block["message_hidden"] = not ctx.allow_samples
    return {
        "job": block,
        "n_events": len(events),
        "order": "newest_first",  # so that a size cut drops the oldest
        "events": [
            {
                "id": event_id,
                "type": event.type,
                "ts": event.ts,
                "data": _event_data(event.type, event.data, ctx.allow_samples),
            }
            for event_id, event in reversed(events[-args["last_n"] :])
        ],
    }


# --- propose_training_config ----------------------------------------------


# One trial (the folds and the refit) costs about this many seconds per cell (rows x columns)
# on the larger sets measured; a run should try about TRIALS_WANTED of them.
SECS_PER_CELL = 6e-6
TRIALS_WANTED = 30
# A trial of a table with few columns costs far more than its cells: the boosting rounds, the
# date and category encodings and the folds are work per row. Measured on tables of a few to about
# 25 columns, one trial took as long as one of 25 to 190 columns (60 for most). A longer run pays
# off only where boosting is the best family, so a table counts as at least half of that, to keep
# the default wait moderate.
MIN_EFFECTIVE_COLUMNS = 30
# On a table of fewer rows, where that is only a few minutes, the run gets more: a table of about
# 40,000 to 60,000 rows of 11 to 17 columns, given the time of 60 columns (8 to 11 minutes instead
# of 4 to 6), judged its derived features and tried more models, and its cross-validated AUC rose
# by 0.002 to 0.006, and the test AUC of a table of 58,000 rows by 0.004 to 0.007; the time of 60
# columns counts up to SHORT_TABLE_SECS (never less than the time of 30), since on tables of
# 130,000 rows and more, twice the time gained nothing.
SHORT_TABLE_COLUMNS = 60
SHORT_TABLE_SECS = 600
# A text model fits all its data in one unit that cannot be cut short, and its first trial may
# take only part of the search time (half of what is left when it starts: 0.15 to 0.25 of the run,
# measured). One trial of two classes costs about 2e-6 seconds per character alone, up to twice
# that inside a run (derived features, categories next to the text) and a loaded machine slows it
# more: a run of 600 s on 31 million characters, or of 180 s on 14 million, left it without a
# model. The run needs about this many seconds per character of text for the model to get a
# trial. More classes cost more: a trial takes about 3 s + 2.4 s per class on 40,000 texts of 150
# characters, so the text term counts ``classes / 2`` times (see ``runtime_need_secs``).
SECS_PER_TEXT_CHAR = 2.8e-5
# A boosting round of a classification target grows one tree per class, so past about ten classes
# the cost of a trial grows with their number. Measured on 100,000 rows of 60 numbers, one round of
# LightGBM, XGBoost and CatBoost took 2.1 (20 classes), 4.9 (50), 8.9 (100) and 30 (355) times what
# it took with 10 classes (each family within 25 % of that), so the table term counts
# ``classes / CLASS_COST_FROM`` times, up to ``MAX_CLASS_FACTOR``.
# A column of lists of numbers (``list``): the run must give the derived features time to judge
# its list statistics, and the choice of derived features gets FEATURE_SHARE (15 %) of the run.
# Judging one list column took about 6e-6 seconds per number of it (two columns of about 1,300
# lists of over 5,000 numbers: neither judged in 300 s, one in 480 s, both in 900 s), so the run
# needs about ten times that, if the table does not need longer already (short lists, such as an
# embedding's frames or a path's points, were judged within the table's own time).
SECS_PER_LIST_NUMBER = 6e-5
CLASS_COST_FROM = 10
MAX_CLASS_FACTOR = 30  # the 30 measured at 355 classes; more classes are not measured
# The longest run time the proposal sets (2 hours). Of three tables of 600,000 rows or more that
# need 1 to 1.7 hours, one scored 0.0087 higher (MAP@3) from a run of the time the data needs than
# from one cut at 30 minutes; the other two did not (0.0001 of R2, none). Four smaller tables moved
# by at most 0.0003 from a longer run.
MAX_RUNTIME_SECS = 7200
MIN_RUNTIME_SECS = 120
# The proposal warns when the run time it proposes is capped at MAX_RUNTIME_SECS and the data
# needs more than this many times that: the models are then cut by time and searched little.
RUNTIME_SHORT_FACTOR = 1.5
# Skew above which a target of 0 or more is suggested for target_transform="log1p". On every
# regression set measured with RMSLE that skewed 0.5 or more, the logarithm helped or held; 1.0
# keeps the tip off targets that are nearly symmetric, except when the ranking metric is RMSLE
# (``metrics.RMSLE_TARGET_SKEW``).
TARGET_SKEW = metrics.TARGET_SKEW
# Skew above which the proposal itself sets target_transform="log1p" (a target of 0 or more that
# the logarithm evens out). On the regression targets measured, every one skewed above 10 lost
# 9% to 70% of its RMSLE and 13% to 35% of its MAE with the logarithm, its RMSE from 7% less to
# 2% more; below 10 the RMSE could grow by 16%, so there it stays a hint unless the call ranks
# the models by smape or rmsle.
LOG1P_SKEW = 10.0
# The metrics that count every class alike: the proposal sets decision="balanced" for them.
BALANCED_METRICS = frozenset({"balanced_accuracy", "mean_per_class_error"})
THRESHOLD_METRICS = frozenset({"f1", "mcc"})  # of two classes, decided by a threshold
RARE_CLASS_SHARE = 0.10  # below this share of the rows, suggest decision="balanced"
# ... and only when the class is also under this fraction of an even share (1 / classes): with
# many classes every one of them is under RARE_CLASS_SHARE, rare or not.
RARE_CLASS_EVEN = 0.5
_SINGLE_ROW_NAMED = 5  # single-row classes a proposal names
# Share of the rows above which the classes a validation by groups cannot learn are not proposed
# for removal: the group column cannot serve then.
GROUP_CLASS_SHARE = 0.5
# A classification target of whole numbers in a row, from 0 or 1 up, between these many classes (a
# rating of 1 to 5, a grade of 0 to 4), may be ordered: suggest the quadratic weighted kappa. A
# measure that few values cover (an age of 17 to 24, a year) does not start there.
ORDERED_CLASSES_MIN = 3
ORDERED_CLASSES_MAX = 10
# A whole-number target read as a number (more than 20 values) that may be class labels instead:
# it takes every whole number from 0 or 1 up, between these many values, each on at least this many
# rows. The rarest value of a count, an amount or an age has a few rows, and an hour or a day of
# the month has fewer than the lowest number of values.
INTEGER_LABELS_MIN = 50
INTEGER_LABELS_MAX = 1000
INTEGER_LABELS_ROWS = 100
# A column named like an identifier (id, user_id, userId, 顧客ID, 番号) or like whom the rows are
# about (subject, patient, customer, query, ... alone) that holds each value in several rows, at
# least REPEATED_ID_GROUPS values, may tie rows together: suggest cv_group_column.
REPEATED_ID_GROUPS = 10
REPEATED_ID_MIN_ROWS = 2  # rows per value, on average
REPEATED_ID_FEW_ROWS = 20  # rows per value, on average, from which the fit's own check takes over
TIME_REPEATED_VALUES = 20  # different values of a time-named column that repeats over rows
# A date column that may order the rows in time: at least this many different dates, rows and
# days from the first to the last (a column of birth dates or of one day does not).
TIME_DATE_VALUES = 20
TIME_DATE_ROWS = 300
TIME_DATE_DAYS = 30
TIME_DATE_MAX_DAYS = 365 * 50  # a column of dates over more years is an attribute, not a series
# Fewer dates or days order the rows too when every date is on this share of the rows or more: a
# period (the week or the month of each row), not the few dates of some events
TIME_PERIOD_SHARE = 0.01
# A column of birth dates is an attribute of the rows, not the time they are in.
_BIRTH_NAME = re.compile(r"(?i)birth|dob|born|生年|誕生")
_IDENTIFIER = ID_WORD
# Whom the rows are about, as the whole name (a plural, digits or punctuation may follow): a
# column that names the one the rows concern, not a trait of it (user_age, session_count).
_ENTITY = re.compile(
    r"(?i:^(?:subject|patient|user|customer|client|member|person|student|employee|driver"
    r"|player|device|session|household|account|query|qid|group)s?[\W\d_]*$)"
)
_ID_NAME = re.compile(f"{_IDENTIFIER.pattern}|{_ENTITY.pattern}")
# A number named for the plural of the one the rows concern is how many of them there are
# (households in a block, customers in a store), not who the row is about.
_ENTITY_COUNT = re.compile(r"(?i:s[\W\d_]*$)")


def _counts_the_entity(col: ColumnProfile) -> bool:
    """Whether ``col`` is a number named for the plural of the entity (a count, not an id)."""
    return (
        col.kind == "numeric"
        and _ENTITY.search(col.name) is not None
        and _ENTITY_COUNT.search(col.name) is not None
    )


# The number of different values of a column per key, as a join's summary names it
# (order_id_nunique): a count, not the identifier it counts
_DIFFERENT_VALUES = re.compile(r"(.+)_nunique(?:_\d+)?")


def _summary_counts(names: list[str]) -> set[str]:
    """The columns of ``names`` that a join's summary made by counting an id: its number of
    different values (order_id_nunique) and the rows with each of its values (product_id_7, beside
    product_id_nunique). Counts, not the identifier they count."""
    counted = {m[1] for n in names if (m := _DIFFERENT_VALUES.fullmatch(n))}
    ids = [c for c in counted if _IDENTIFIER.search(c)]
    return {
        n
        for n in names
        if _DIFFERENT_VALUES.fullmatch(n) or any(n.startswith(f"{c}_") for c in ids)
    }


def class_count(y: pd.Series, task: str) -> int:
    """The number of classes of a classification target (2 for any other task: the base of
    ``runtime_need_secs``)."""
    return int(y.nunique()) if task == "classification" else 2


# Preparing the columns is Python work per column, whatever the rows, and per column it grows with
# their number: on 823 rows it took about 5 ms per column at 20,000 columns and 10 ms at 100,000
# (1,060 s before the first model could start, a run of 600 s ended with none after 1,100 s), on
# a machine under some load. That is
# PREP_BASE_SECS + PREP_SLOPE_SECS x columns per column. A run shorter than twice the time the
# preparation takes has little left to search.
PREP_BASE_SECS = 0.0033
PREP_SLOPE_SECS = 7e-8
WIDE_PREP_FACTOR = 2
# A table with this many times more input columns than rows (and at least WIDE_MIN_COLUMNS of
# them) gives the models more chance patterns than rows to check them on. Tables of thousands of
# columns on thousands of rows have up to 1.1 times as many columns as rows; tables of gene
# measurements, on tens or hundreds of rows, have 99 to 362 times as many.
WIDE_RATIO = 10
WIDE_MIN_COLUMNS = 500


def prep_floor_secs(columns: int) -> float:
    """Seconds that preparing ``columns`` input columns takes at least (``PREP_BASE_SECS``)."""
    columns = max(0, columns)
    return columns * (PREP_BASE_SECS + PREP_SLOPE_SECS * columns)


def runtime_need_secs(
    dataset: Dataset, profile: DatasetProfile | None = None, classes: int = 2
) -> float:
    """Seconds a run needs to try about ``TRIALS_WANTED`` models on ``dataset`` (its rows times its
    columns, a table of fewer than ``MIN_EFFECTIVE_COLUMNS`` columns counting as that many, or as
    ``SHORT_TABLE_COLUMNS`` up to ``SHORT_TABLE_SECS`` whatever the classes, unless all
    its inputs are prose, identifiers or constants), or, when ``profile`` shows prose columns
    (the first ``MAX_PROSE`` are read), to give a text model one trial (``SECS_PER_TEXT_CHAR``,
    times ``classes / 2`` for a classification target of more than two ``classes``), if that is
    more. The table term counts ``classes / CLASS_COST_FROM`` times (at most ``MAX_CLASS_FACTOR``)
    for a target of more than ``CLASS_COST_FROM`` classes; the numbers of its list columns
    ``SECS_PER_LIST_NUMBER`` each, if that is more."""
    columns = max(1, dataset.n_cols - 1)
    prose = [] if profile is None else [c for c in profile.columns if c.mean_length is not None]
    unused = [] if profile is None else [c for c in profile.columns if c.kind in ("id", "constant")]
    short = False
    if columns - len(unused) > len(prose):  # else no column is left for the trials the floor counts
        short = columns < MIN_EFFECTIVE_COLUMNS
        columns = max(columns, MIN_EFFECTIVE_COLUMNS)
    per_column = dataset.n_rows * SECS_PER_CELL * TRIALS_WANTED
    per_column *= min(MAX_CLASS_FACTOR, max(1.0, classes / CLASS_COST_FROM))
    need = per_column * columns
    if short:
        need = max(need, min(per_column * SHORT_TABLE_COLUMNS, SHORT_TABLE_SECS))
    if profile is None:
        return need
    numbers = dataset.n_rows * sum(
        c.list_numbers * (1 - c.missing_rate) for c in profile.columns if c.list_numbers
    )
    need = max(need, numbers * SECS_PER_LIST_NUMBER)
    chars = dataset.n_rows * sum(c.mean_length * (1 - c.missing_rate) for c in prose[:MAX_PROSE])
    return max(need, chars * SECS_PER_TEXT_CHAR * max(1, classes / 2))


def _runtime_secs(dataset: Dataset, profile: DatasetProfile | None = None, classes: int = 2) -> int:
    """The proposed run time: ``runtime_need_secs`` in whole minutes, from 2 to 120 minutes."""
    minutes = math.ceil(runtime_need_secs(dataset, profile, classes) / 60)
    return min(MAX_RUNTIME_SECS, max(MIN_RUNTIME_SECS, minutes * 60))


def is_skewed_target(y: pd.Series, task: str) -> bool:
    """A non-negative regression target skewed enough (``TARGET_SKEW``) that
    ``target_transform="log1p"`` may pay."""
    return target_skewness(y, task) is not None


# base_column is suggested for a column from which the target differs by at most this share of its
# own spread (a price from the last price; a column that only moves with it, on another scale, does
# not pass).
NEAR_SPREAD = 0.2


def _stays_near(sample: pd.DataFrame, target: str, columns: list[str]) -> str | None:
    """The column of ``columns`` the target stays nearest to, within ``NEAR_SPREAD``, or None."""
    y = pd.to_numeric(sample[target], errors="coerce")
    spread = {}
    for column in columns:
        if pd.api.types.is_numeric_dtype(sample[column]):
            spread[column] = (y - sample[column]).std() / y.std()
    near = {c: v for c, v in spread.items() if v <= NEAR_SPREAD}
    return min(near, key=near.get) if near else None


def target_skewness(y: pd.Series, task: str, sort_metric: str = "auto") -> float | None:
    """The skewness of a regression target that ``is_skewed_target`` (for this ranking metric),
    else None."""
    y = y.dropna()
    if task != "regression" or len(y) == 0 or not pd.api.types.is_numeric_dtype(y):
        return None
    return metrics.log1p_skew(y.to_numpy(dtype=float), metrics.skew_limit(sort_metric))


def ordered_classes(y: pd.Series, task: str) -> tuple[int, int] | None:
    """The lowest and highest class of a classification target whose values are
    ``ORDERED_CLASSES_MIN`` to ``ORDERED_CLASSES_MAX`` whole numbers in a row starting at 0 or 1,
    else None."""
    y = y.dropna()
    if (
        task != "classification"
        or pd.api.types.is_bool_dtype(y)
        or not pd.api.types.is_numeric_dtype(y)
    ):
        return None
    values = np.sort(y.unique())
    if not ORDERED_CLASSES_MIN <= len(values) <= ORDERED_CLASSES_MAX:
        return None
    if (values != np.round(values)).any() or values[-1] - values[0] + 1 != len(values):
        return None
    if values[0] not in (0, 1):
        return None
    return int(values[0]), int(values[-1])


def integer_labels(y: pd.Series, task: str) -> tuple[int, int] | None:
    """The number of values and the rows of the rarest one of a regression target of whole numbers
    that may be class labels: ``INTEGER_LABELS_MIN`` to ``INTEGER_LABELS_MAX`` values that are all
    the whole numbers from 0 or 1 up, each on ``INTEGER_LABELS_ROWS`` rows or more; else None. One
    count of the values of the whole target column."""
    y = y.dropna()
    if (
        task != "regression"
        or pd.api.types.is_bool_dtype(y)
        or not pd.api.types.is_numeric_dtype(y)
    ):
        return None
    if y.iloc[:100_000].nunique() > INTEGER_LABELS_MAX:  # a measure: no count of the whole column
        return None
    counts = y.value_counts()
    if not INTEGER_LABELS_MIN <= len(counts) <= INTEGER_LABELS_MAX:
        return None
    values = np.sort(counts.index.to_numpy(dtype=float))
    if (values != np.round(values)).any() or values[0] not in (0, 1):
        return None
    if values[-1] - values[0] + 1 != len(values) or counts.min() < INTEGER_LABELS_ROWS:
        return None
    return len(values), int(counts.min())


# A number to predict that is named like a time, next to a column of 0 and 1 named like an event
# that may or may not have happened by the end of the follow-up: a survival table (the time is cut
# short for the rows where the event did not happen). The names are read by whole words (``is_dead``
# has the word dead, ``deadline_days`` and ``prevented`` have neither).
_NAME_WORDS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+")
_TIME_NAMES = {"futime", "time", "duration", "tenure", "survival", "followup"}  # the whole name
_TIME_LEADS = {("time", "to"), ("days", "to"), ("months", "to"), ("weeks", "to")}  # time_to_event
_TIME_TAILS = {
    "survival",
    "follow",
    "followup",
    "event",
    "os",
    "pfs",
}  # survival_time, follow_up_time
_EVENT_WORDS = {
    *("event", "death", "dead", "died", "censor", "censored", "churn", "churned", "exited"),
    *("attrition", "relapse", "cancelled", "canceled", "terminated", "failed", "failure"),
}
_STRONG_TIME_WORDS = {"futime", "survival", "followup", "follow"}  # next to which ``status`` counts


def _words(name: str) -> list[str]:
    return [w.lower() for w in _NAME_WORDS.findall(name)]


def _is_time_name(words: list[str]) -> bool:
    return (
        (len(words) == 1 and words[0] in _TIME_NAMES)
        or tuple(words[:2]) in _TIME_LEADS
        or (len(words) >= 2 and words[-1] in {"time", "duration"} and words[-2] in _TIME_TAILS)
        or (len(words) >= 3 and words[-2:] == ["up", "time"] and words[-3] == "follow")
    )


def survival_event_column(
    profile: DatasetProfile, target: str, y: pd.Series, task: str
) -> str | None:
    """The first column of 0 and 1 (no missing value, both present) named like an event
    (``_EVENT_WORDS``) when the target is a number of 0 or more with more than 20 values named like
    a time (``_is_time_name``): the rows where it is 0 have a time that was cut short, which
    ``event_column`` lets the model use. A column named ``status`` counts next to a strongly
    named time (``futime``, ``survival``, ``follow``). Else None."""
    y = y.dropna()
    time_words = _words(target)
    if (
        task != "regression"
        or not _is_time_name(time_words)
        or not pd.api.types.is_numeric_dtype(y)
        or pd.api.types.is_bool_dtype(y)
        or y.nunique() <= 20
        or float(y.min()) < 0
    ):
        return None
    strong = bool(_STRONG_TIME_WORDS & set(time_words))
    for col in profile.columns:
        words = set(_words(col.name))
        named = bool(_EVENT_WORDS & words) or (strong and "status" in words)
        if col.name == target or not named or col.n_unique != 2 or col.missing_rate > 0:
            continue
        stats = col.stats or {}  # a few values of numbers are profiled as categories
        if (
            col.kind in ("numeric", "categorical")
            and (stats.get("min"), stats.get("max")) == (0, 1)
            and stats.get("mean", 0) > 0
        ):
            return col.name
    return None


def _condition_value(text: str) -> str:
    """A value as a Slice rows condition reads it back: in quotes when it holds & or | or begins
    with a quote (double quotes, single ones when it holds a double quote)."""
    if not any(c in text for c in "&|") and not text.startswith(("'", '"')):
        return text
    return f"'{text}'" if '"' in text else f'"{text}"'


def rare_class_share(y: pd.Series, task: str) -> float | None:
    """The share of the rarest class when it is under ``RARE_CLASS_SHARE`` and under
    ``RARE_CLASS_EVEN`` of an even share, 1 / classes (where ``decision="balanced"`` may pay),
    else None."""
    y = y.dropna()
    if task != "classification" or y.nunique() < 2:
        return None
    share = float(y.value_counts(normalize=True).min())
    rare = share < RARE_CLASS_SHARE and share < RARE_CLASS_EVEN / y.nunique()
    return share if rare else None


def single_row_classes(y: pd.Series, task: str) -> list:
    """The classes of a classification target that only 1 row holds, which training refuses
    (``validate_target``), in label order; none when training refuses the target for its many
    classes first."""
    if task != "classification" or too_many_classes(y.nunique(), len(y)):
        return []
    counts = y.value_counts()
    return [label for label in _sorted_labels(y.dropna()) if counts[label] == 1]


def classes_in_one_group(y: pd.Series, groups: pd.Series) -> list:
    """The classes of more than 1 row whose rows all hold one value of ``groups`` (a missing
    value counts as one), in label order: validation by groups leaves such a class out of the
    training rows of its fold, which training refuses. None when training refuses the target for
    its many classes first; a class of 1 row is ``single_row_classes``'."""
    frame = pd.DataFrame({"y": y.to_numpy(), "g": groups.to_numpy()}).dropna(subset=["y"])
    if too_many_classes(frame["y"].nunique(), len(frame)):
        return []
    rows = frame["y"].value_counts()
    counts = frame.groupby("y")["g"].nunique(dropna=False)
    return [c for c in _sorted_labels(frame["y"]) if counts[c] < 2 and rows[c] > 1]


def _last_class_share(y: pd.Series) -> float:
    """The share of the rows that hold the class listed last (the one F1 scores)."""
    y = y.dropna()
    return float((y == _sorted_labels(y)[-1]).mean())


def recommended_metric(y: pd.Series, task: str) -> str:
    """The ranking metric that suits the data when the user names none: average precision
    (``aucpr``) for two classes whose last-listed one is rare (under ``RARE_CLASS_SHARE`` of the
    rows), which log loss and accuracy hide behind the common class; else ``auto`` (log loss or
    RMSE). Average precision is that of the class listed last, so it must be the rare one."""
    y = y.dropna()
    if rare_class_share(y, task) is None or y.nunique() != 2:
        return "auto"
    rare = y.value_counts().idxmin()
    return "aucpr" if rare == _sorted_labels(y)[-1] else "auto"


# A test dataset whose rows hold, in at least this share, values of the column that the train
# dataset holds too, is predicted for the values the model has seen.
TEST_SEEN_SHARE = 0.9
# ... and at most this share of the rows of every test dataset has a value the train rows hold: the
# test rows are about other values, which a validation that holds out whole values mimics.
TEST_UNSEEN_SHARE = 0.1
TEST_BETWEEN_SHARE = 0.1  # of test rows dated within the training span: other days between


# The dates of the test data are all after the training ones when at least this share of them is
# after the last training date: the rows to predict are later, which a validation in time mimics.
TEST_LATER_SHARE = 0.99


def _utc_naive(dates):
    """``dates`` (a series of datetimes, or one timestamp) as naive UTC: a date with an offset is
    converted, a naive one is taken as UTC, so that dates of both kinds can be compared."""
    if isinstance(dates, pd.Timestamp):
        return dates.tz_convert("UTC").tz_localize(None) if dates.tzinfo else dates
    return dates.dt.tz_convert("UTC").dt.tz_localize(None) if dates.dt.tz is not None else dates


def test_dates_later(
    storage,
    conn,
    dataset: Dataset,
    column: str,
    last: pd.Timestamp,
    dayfirst: bool | None = None,
    sample_rows: int = _SAMPLE_ROWS,
) -> bool:
    """Whether every test dataset of the project that holds ``column`` has, in at least
    ``TEST_LATER_SHARE`` of its rows (a sample of ``sample_rows``), a date after ``last`` (the last
    date of the training rows), and at least one test dataset holds it. The dates are read as the
    training ones (``dayfirst``) and compared in UTC."""
    if dataset.type != DatasetType.TRAIN:
        return False
    last = _utc_naive(last)
    shares = []
    for other in projects.list_datasets(conn, dataset.project_id):
        if other.type != DatasetType.TEST or column not in {name for name, _ in other.schema}:
            continue
        values = ingest.read_dataset_runs(storage, other, sample_rows, [column])[column]
        dates = _utc_naive(parse_datetimes(values, dayfirst).dropna())
        if len(dates):
            shares.append(float((dates > last).mean()))
    return bool(shares) and all(share >= TEST_LATER_SHARE for share in shares)


def larger_numbers_in_test(
    storage, conn, dataset: Dataset, column: str, sample_rows: int = _SAMPLE_ROWS
) -> pd.Series | None:
    """The training values of ``column`` when it may count the time of each row, with the rows to
    predict after the training ones: a number with ``TIME_REPEATED_VALUES`` or more different
    values and no missing one, each on two training rows or more on average (the hour or the step
    of a row), where every test dataset of the project that holds it has in at least
    ``TEST_LATER_SHARE`` of its rows (a sample of ``sample_rows``) a value above all of them, and
    at least one test dataset holds it; else None."""
    if dataset.type != DatasetType.TRAIN:
        return None
    values = ingest.read_dataset(storage, dataset, [column])[column]
    if not pd.api.types.is_numeric_dtype(values) or values.isna().any():
        return None
    distinct = values.nunique()
    if distinct < TIME_REPEATED_VALUES or len(values) < 2 * distinct:
        return None
    last = values.max()
    shares = []
    for other in projects.list_datasets(conn, dataset.project_id):
        if other.type != DatasetType.TEST or column not in {name for name, _ in other.schema}:
            continue
        read = ingest.read_dataset_runs(storage, other, sample_rows, [column])[column]
        later = pd.to_numeric(read, errors="coerce").dropna()
        if len(later):
            shares.append(float((later > last).mean()))
    return values if shares and all(share >= TEST_LATER_SHARE for share in shares) else None


def test_dates_between(
    storage,
    conn,
    dataset: Dataset,
    column: str,
    known: pd.Series,
    dayfirst: bool | None = None,
    sample_rows: int = _SAMPLE_ROWS,
) -> bool:
    """Whether every test dataset of the project that holds ``column`` has, in a sample of
    ``sample_rows`` of its rows, at most ``TEST_UNSEEN_SHARE`` of them on a date of ``known`` (the
    dates of the training rows) and at least ``TEST_BETWEEN_SHARE`` dated from the first to the
    last of them, and at least one test dataset holds it: the rows to predict are of other dates
    between the training ones. The dates are compared as read (``dayfirst``), in UTC, so a date
    written in another form is the same date."""
    if dataset.type != DatasetType.TRAIN:
        return False
    known = _utc_naive(known.dropna())
    first, last, seen = known.min(), known.max(), set(known.unique())
    shares = []
    for other in projects.list_datasets(conn, dataset.project_id):
        if other.type != DatasetType.TEST or column not in {name for name, _ in other.schema}:
            continue
        values = ingest.read_dataset_runs(storage, other, sample_rows, [column])[column]
        dates = _utc_naive(parse_datetimes(values, dayfirst).dropna())
        if len(dates):
            shares.append(
                (float(dates.isin(seen).mean()), float(dates.between(first, last).mean()))
            )
    return bool(shares) and all(
        same <= TEST_UNSEEN_SHARE and between >= TEST_BETWEEN_SHARE for same, between in shares
    )


def test_seen_shares(
    storage, conn, dataset: Dataset, column: str, sample_rows: int = _SAMPLE_ROWS
) -> list[float]:
    """For each test dataset of the project that holds ``column``, the share of its rows (a sample
    of ``sample_rows``) that have a value ``dataset`` (a train dataset) holds too, in any of its
    rows; empty when no test dataset holds the column. A prediction dataset is not asked: a batch
    prediction keeps the columns of the data it was made from, so it holds the values of its own
    input."""
    if dataset.type != DatasetType.TRAIN:
        return []
    seen = None
    shares = []
    for other in projects.list_datasets(conn, dataset.project_id):
        if other.type != DatasetType.TEST or column not in {name for name, _ in other.schema}:
            continue
        if seen is None:
            seen = set(_value_keys(ingest.read_dataset(storage, dataset, [column])[column]))
        values = _value_keys(
            ingest.read_dataset_runs(storage, other, sample_rows, [column])[column]
        )
        if len(values):
            shares.append(float(values.isin(seen).mean()))
    return shares


def _value_keys(values: pd.Series) -> pd.Series:
    """The values of a column as text, whole numbers without a fraction (a column of numbers in
    the training rows and of text in the test rows holds the same values: 17 and "17"; 17.0 and
    17), the missing ones left out."""
    values = values.dropna()
    if pd.api.types.is_float_dtype(values) and bool((values % 1 == 0).all()):
        values = values.astype("int64")
    return values.astype(str)


def repeated_values_in_test(
    storage, conn, dataset: Dataset, column: str, sample_rows: int = _SAMPLE_ROWS
) -> bool:
    """Whether a test dataset of the project holds ``column`` and at least ``TEST_SEEN_SHARE`` of
    its rows have a value that ``dataset`` (a train dataset) holds too (``test_seen_shares``)."""
    return any(
        share >= TEST_SEEN_SHARE
        for share in test_seen_shares(storage, conn, dataset, column, sample_rows)
    )


def other_values_in_test(
    storage, conn, dataset: Dataset, column: str, sample_rows: int = _SAMPLE_ROWS
) -> bool:
    """Whether every test dataset of the project that holds ``column`` has, in at most
    ``TEST_UNSEEN_SHARE`` of its rows, a value that ``dataset`` (a train dataset) holds too, and at
    least one test dataset holds it: the test rows are about values the training rows do not
    have."""
    shares = test_seen_shares(storage, conn, dataset, column, sample_rows)
    return bool(shares) and all(share <= TEST_UNSEEN_SHARE for share in shares)


def repeated_id_columns(profile: DatasetProfile, target: str) -> list[ColumnProfile]:
    """The columns other than ``target`` that are named like an identifier (failing that, for
    the entity the rows are about) and repeat their values over rows (``REPEATED_ID_GROUPS`` or
    more values, ``REPEATED_ID_MIN_ROWS`` rows each on average), where ``cv_group_column`` may
    keep the validation honest, the identifiers first; failing those, the one column whose values
    each come back on a few rows and that gives the target away alone; else none."""
    counts = _summary_counts([col.name for col in profile.columns])
    found = [
        col
        for col in profile.columns
        if col.name != target
        and col.kind in ("categorical", "numeric", "text")
        and _ID_NAME.search(col.name)
        and not _counts_the_entity(col)
        and col.name not in counts
        and col.n_unique >= REPEATED_ID_GROUPS
        and profile.n_rows >= REPEATED_ID_MIN_ROWS * col.n_unique
    ]
    # A column named like an identifier comes before one named for the entity.
    found.sort(key=lambda col: _IDENTIFIER.search(col.name) is None)
    if found:
        return found
    # Whatever it is named, a column of values that each come back on a few rows (under
    # ``REPEATED_ID_FEW_ROWS``, which the fit's own check of repeated values leaves to this one) and
    # that gives the target away on its own (its value fixes the target, or nearly) ties rows that
    # share the target together. Whole-number codes are left to the name rule: a number may be a
    # count or a code that fixes the target for another reason.
    alone = {s.column for s in profile.leak_suspects if s.reason in (PREDICTS_ALONE, DETERMINES)}
    return [
        col
        for col in profile.columns
        if col.name in alone
        and col.kind in ("categorical", "text")
        and col.n_unique >= REPEATED_ID_GROUPS
        and REPEATED_ID_MIN_ROWS * col.n_unique
        <= profile.n_rows
        < REPEATED_ID_FEW_ROWS * col.n_unique
    ][:1]


def repeated_id_column(profile: DatasetProfile, target: str) -> ColumnProfile | None:
    """The first of ``repeated_id_columns``, else None."""
    return next(iter(repeated_id_columns(profile, target)), None)


REPEATED_ID_CANDIDATES = 5  # columns whose test values are compared with the training rows
SCREEN_COLUMNS = 100  # columns read at once to rule out those whose test values are no news
COMPARED_IN_FULL = 20  # columns of a kind then compared with all the training rows, at most


def repeated_id_choice(
    storage,
    conn,
    dataset: Dataset,
    profile: DatasetProfile,
    target: str,
    sample_rows: int = _SAMPLE_ROWS,
) -> ColumnProfile | None:
    """The repeated column to offer: the first of ``repeated_id_columns`` (``found[0]``), unless
    the test data repeats it and a later one (at most ``REPEATED_ID_CANDIDATES`` in all) has test
    rows of almost no value the training rows hold (``other_values_in_test``): the first of those.
    A column that no test dataset holds stays the first choice, as a column of the test rows
    cannot be compared. A subject number that runs through every block of the data (``id``)
    repeats its values in the test rows, while the person it numbers (``iid``) does not, and the
    person is the group. The proposal and the analysis page both use it, so they agree."""
    found = repeated_id_columns(profile, target)
    if not found:
        return None
    if found[0].name in absent_from_test(
        conn, dataset, [col.name for col in found], (DatasetType.TEST,)
    ):
        return found[0]
    for col in found[:REPEATED_ID_CANDIDATES]:
        if _is_plain(col.name) and other_values_in_test(
            storage, conn, dataset, col.name, sample_rows
        ):
            return col
    return found[0]


def _groups_for_test(
    ctx: ToolContext, dataset: Dataset, repeated: ColumnProfile, left_out_here, rows: int
) -> bool:
    """Whether ``repeated`` (the choice of ``repeated_id_choice``) is proposed as group_column:
    the test rows do not hold its values, or the test data lacks it."""
    if repeated_values_in_test(ctx.storage, ctx.conn, dataset, repeated.name, rows):
        return False
    return repeated.name in left_out_here or (
        _is_plain(repeated.name)
        and other_values_in_test(ctx.storage, ctx.conn, dataset, repeated.name, rows)
    )


def _group_for_test_warning(column: str) -> dict:
    """The warning for a column proposed as group_column because the test data is made of other
    values of it."""
    return _warning(
        "group_column_for_test",
        f"column '{column}' repeats over rows, and almost no row of the test data of this "
        "project has a value the training rows hold, so it is proposed as group_column: the "
        "validation holds out whole values, as the test data is made of other values; leave "
        "group_column empty to validate on shuffled rows",
        column=column,
    )


# A column whose values are on fewer than ``REPEATED_ID_MIN_ROWS`` rows on average still ties rows
# together when this share of the rows (or more) has a value that another row has too: a person
# seen once in most rows and back in many (the rows of one patient).
REPEATED_ROWS_SHARE = 0.2


_NOT_ASKED = object()  # (``propose_training_config``: ``new_values_column`` not run yet)


def new_values_column(
    storage,
    conn,
    dataset: Dataset,
    profile: DatasetProfile,
    target: str,
    sample_rows: int = _SAMPLE_ROWS,
) -> ColumnProfile | None:
    """A category, text or whole-number input whose values repeat over rows
    (``REPEATED_ID_GROUPS`` or more values, ``REPEATED_ID_MIN_ROWS`` rows each on average, or
    else ``REPEATED_ROWS_SHARE`` of the rows with a value another row has) and whose test rows
    hold almost no value the training rows hold (``other_values_in_test``): the rows to predict
    are about new values of it (job titles no training row has, say; patients that are not in
    the training rows), which shuffled validation never shows it, so its score looks better than
    the predictions. A column named like an id whose values are on two rows or more is
    ``repeated_id_choice``'s. Every such column is compared with a sample of the training rows;
    of those it does not rule out, the categories and texts and then the numbers, at most
    ``COMPARED_IN_FULL`` of each, the ones with the most values first, with all of them; else
    None."""
    candidates = sorted(
        (
            col
            for col in profile.columns
            if col.name != target
            and (col.kind in ("categorical", "text") or (col.kind == "numeric" and col.span))
            # (a name that is an id's with the values on two rows or more is the id rule's)
            and not (
                _ID_NAME.search(col.name) and profile.n_rows >= REPEATED_ID_MIN_ROWS * col.n_unique
            )
            and not _counts_the_entity(col)
            and _is_plain(col.name)
            and col.n_unique >= REPEATED_ID_GROUPS
            and col.n_unique <= 0.9 * profile.n_rows  # (a fifth of the rows share a value)
        ),
        key=lambda col: -col.n_unique,
    )
    names = [col.name for col in candidates]
    possible = _possibly_new_in_test(storage, conn, dataset, names, sample_rows)
    # Each of the rest is compared with all the training rows, so a few of each kind, the
    # categories and texts first: neither kind must push the other out.
    compared = [
        col
        for numeric in (False, True)
        for col in [
            c for c in candidates if c.name in possible and (c.kind == "numeric") is numeric
        ][:COMPARED_IN_FULL]
    ]
    for col in compared:
        if not other_values_in_test(storage, conn, dataset, col.name, sample_rows):
            continue
        values = ingest.read_dataset(storage, dataset, [col.name])[col.name]
        if col.kind == "numeric" and (
            integer_date_format(values) is not None
            or not _test_within_range(storage, conn, dataset, col.name, values, sample_rows)
        ):
            continue  # a time, or numbers that go on beyond the training rows: no other people
        if profile.n_rows >= REPEATED_ID_MIN_ROWS * col.n_unique:
            return col
        keys = _value_keys(values)
        if len(keys) and float(keys.duplicated(keep=False).mean()) >= REPEATED_ROWS_SHARE:
            return col
    return None


def _possibly_new_in_test(
    storage, conn, dataset: Dataset, columns: list[str], sample_rows: int
) -> set[str]:
    """Those of ``columns`` that ``other_values_in_test`` may be true of: a test dataset of the
    project holds values of it (in the sample ``test_seen_shares`` takes), and none has more than
    ``TEST_UNSEEN_SHARE`` of them among the values of a sample of ``dataset``'s rows. The whole of
    the training rows holds no fewer of them, so the rest are ruled out, and a wide table is read
    in blocks of columns instead of once per column."""
    if dataset.type != DatasetType.TRAIN:
        return set()
    tests = [
        d for d in projects.list_datasets(conn, dataset.project_id) if d.type == DatasetType.TEST
    ]
    held_values, seen = set(), set()
    for start in range(0, len(columns), SCREEN_COLUMNS):
        block = columns[start : start + SCREEN_COLUMNS]
        train = None
        for other in tests:
            held = {name for name, _ in other.schema}
            if not (shared := [c for c in block if c in held]):
                continue
            if train is None:
                train = ingest.read_dataset_runs(storage, dataset, sample_rows, block)
            test = ingest.read_dataset_runs(storage, other, sample_rows, shared)
            for name in shared:
                if not len(values := _value_keys(test[name])):
                    continue
                held_values.add(name)
                if values.isin(set(_value_keys(train[name]))).mean() > TEST_UNSEEN_SHARE:
                    seen.add(name)
    return held_values - seen


def _test_within_range(
    storage, conn, dataset: Dataset, column: str, values: pd.Series, sample_rows: int
) -> bool:
    """Whether the test rows that hold ``column`` (a sample of ``sample_rows``) have it, at least
    ``TEST_SEEN_SHARE`` of them, between the lowest and the highest value of ``values``, the
    training rows' own: values of other persons lie among the training ones, those of later rows
    beyond them."""
    low, high = values.min(), values.max()
    inside = []
    for other in projects.list_datasets(conn, dataset.project_id):
        if other.type == DatasetType.TEST and column in {name for name, _ in other.schema}:
            test = ingest.read_dataset_runs(storage, other, sample_rows, [column])[column]
            test = pd.to_numeric(test, errors="coerce").dropna()
            if len(test):
                inside.append(float(test.between(low, high).mean()))
    return all(share >= TEST_SEEN_SHARE for share in inside)


def _date_group_for_test(
    ctx: ToolContext, dataset: Dataset, profile: DatasetProfile, target: str, rows: int
) -> str | None:
    """The date column (``date_time_column``) that repeats its dates over rows as a group column
    does (``REPEATED_ID_GROUPS`` or more dates, ``REPEATED_ID_MIN_ROWS`` rows each on average)
    and whose dates the rows of every test dataset of the project that holds it mostly lack,
    though many fall within the span of the training dates (``test_dates_between``): the test
    rows are of other days between those of the training rows. Else None; at once when the
    project has no test data."""
    if dataset.type != DatasetType.TRAIN or not any(
        other.type == DatasetType.TEST
        for other in projects.list_datasets(ctx.conn, dataset.project_id)
    ):
        return None
    date = date_time_column(ctx, dataset, profile, target)
    if not date:
        return None
    column, dates = date
    if dates.nunique() < REPEATED_ID_GROUPS or len(dates) < REPEATED_ID_MIN_ROWS * dates.nunique():
        return None
    raw = ingest.read_dataset(ctx.storage, dataset, [column])[column]
    first = None if pd.api.types.is_datetime64_any_dtype(raw) else is_day_first(raw)
    known = parse_datetimes(raw, first)  # as the test dates are read
    if not test_dates_between(ctx.storage, ctx.conn, dataset, column, known, first, rows):
        return None
    return column


# Rows whose value of a column repeats and nearly always comes with one answer may be copies of one
# thing (the same scene shot twice, one item listed again): shuffled validation then puts copies on
# both sides and scores too well. A column is taken for such a tie when, over the rows of the sample
# with an answer of a classification target, its values come back on few rows (under
# TIED_ROWS_PER_VALUE on average; more is left to the id rules), TIED_MIN_GROUPS or more of them
# repeat and hold TIED_MIN_SHARE of the rows, TIED_PURITY of those groups hold one answer, far more
# than shuffled answers would give (TIED_CHANCE), and the next value in sorted order shares the
# answer less often than a column that simply decides it (TIED_NEIGHBOURS): copies share the answer
# within one value, not with the values next to it. Over the local tables (34 with a classification
# target), no column met all of them; an image table whose repeated angle marked the same scene
# did (purity 0.977, neighbours 0.777), a number that decides the answer did not (neighbours 0.999).
TIED_ROWS_PER_VALUE = 5
TIED_MIN_GROUPS = 20
TIED_MIN_SHARE = 0.1
TIED_PURITY = 0.95
TIED_CHANCE = 0.7
TIED_NEIGHBOURS = 0.9
TIED_MAX_CLASSES = 50
TIED_CANDIDATES = 20  # columns read, the ones whose values repeat least first


def tied_values_column(
    storage,
    conn,
    dataset: Dataset,
    profile: DatasetProfile,
    target: str,
    sample_rows: int = _SAMPLE_ROWS,
) -> tuple[str, dict] | None:
    """The column whose repeated values tie rows together (see TIED_PURITY), with its figures,
    else None. Only for a classification target of at most ``TIED_MAX_CLASSES`` classes. A column
    whose values the rows of a test dataset mostly share with the training rows is no such
    column: copies in the rows to predict too are what shuffled validation shows faithfully."""
    candidates = sorted(
        (
            col
            for col in profile.columns
            if col.name != target
            and col.kind in ("numeric", "categorical", "text", "id")
            and _is_plain(col.name)
            and col.n_unique >= TIED_MIN_GROUPS
            and profile.n_rows < TIED_ROWS_PER_VALUE * col.n_unique
            # repeats on TIED_MIN_SHARE of the rows leave at most this many values
            and col.n_unique <= (1 - TIED_MIN_SHARE / 2) * profile.n_rows
        ),
        key=lambda col: profile.n_rows / col.n_unique,
    )[:TIED_CANDIDATES]
    if not candidates:
        return None
    frame = ingest.read_dataset_runs(
        storage, dataset, sample_rows, [target, *(c.name for c in candidates)]
    )
    y = frame[target]
    known = y.notna().to_numpy()
    if y[known].nunique() < 2 or y[known].nunique() > TIED_MAX_CLASSES:
        return None
    shares = y[known].value_counts(normalize=True).to_numpy()
    best = None
    for col in candidates:
        values, answers = frame[col.name][known], y[known]
        held = values.notna().to_numpy()
        values, answers = values[held], answers[held]
        if not len(values) or len(values) >= TIED_ROWS_PER_VALUE * values.nunique():
            continue
        sizes = values.value_counts()
        repeated = values.isin(sizes[sizes >= 2].index).to_numpy()
        if repeated.mean() < TIED_MIN_SHARE:
            continue
        groups = pd.DataFrame({"v": values[repeated], "y": answers[repeated]}).groupby("v")["y"]
        counts = groups.agg(["nunique", "size"])
        if len(counts) < TIED_MIN_GROUPS:
            continue
        purity = float((counts["nunique"] == 1).mean())
        chance = float(np.mean([np.sum(shares**k) for k in counts["size"]]))
        if purity < TIED_PURITY or chance > TIED_CHANCE:
            continue
        modal = (
            pd.DataFrame({"v": values, "y": answers})
            .groupby("v")["y"]
            .agg(lambda a: a.mode().iloc[0])
            .sort_index()
            .to_numpy()
        )
        neighbours = float((modal[:-1] == modal[1:]).mean())
        if neighbours > TIED_NEIGHBOURS:
            continue
        figures = {"groups": len(counts), "share": float(repeated.mean()), "purity": purity}
        if (best is None or figures["share"] > best[1]["share"]) and not repeated_values_in_test(
            storage, conn, dataset, col.name, sample_rows
        ):
            best = (col.name, figures)
    return best


def time_index_column(profile: DatasetProfile, target: str, n_rows: int) -> ColumnProfile | None:
    """The first column other than ``target`` that holds a different whole number on every row
    of the sample the profile rests on (an id column to the profile, with no gap), is named like
    a time (``date_id``, ``day_idx``) and runs through consecutive numbers over the ``n_rows``
    rows of the dataset: a day or period counter, which ``time_column`` can use; else None."""
    return next(
        (
            col
            for col in profile.columns
            if col.name != target
            and col.kind == "id"
            and col.missing_rate == 0
            and col.span is not None
            and is_time_counter(col.name, 0, col.span - 1, n_rows)
        ),
        None,
    )


def repeated_time_column(
    ctx: ToolContext, dataset: Dataset, profile: DatasetProfile, target: str
) -> tuple[str, int] | None:
    """The first column other than ``target`` with a counter's name (``date_id``) that runs
    through ``TIME_REPEATED_VALUES`` or more consecutive whole numbers with no missing value,
    each on two rows or more on average of the whole dataset (the day or period of each row):
    its name and number of different values; else None. Each candidate is read whole, since the
    profile's sample of a large file sees only some of its values."""
    for col in profile.columns:
        if col.name == target or col.kind == "id" or col.span is None:
            continue
        if not is_counter_name(col.name):
            continue
        values = ingest.read_dataset(ctx.storage, dataset, [col.name])[col.name]
        if values.isna().any():
            continue
        distinct = int(values.nunique())
        if (
            distinct >= TIME_REPEATED_VALUES
            and dataset.n_rows >= 2 * distinct
            and is_time_counter(
                col.name, int(values.min()), int(values.max()), distinct, repeated=True
            )
        ):
            return col.name, distinct
    return None


def date_time_column(
    ctx: ToolContext, dataset: Dataset, profile: DatasetProfile, target: str
) -> tuple[str, pd.Series] | None:
    """The first plain-named column of dates other than ``target`` with no missing
    value, ``TIME_DATE_VALUES`` or more different dates and ``TIME_DATE_DAYS`` or more days from
    the first to the last, or two or more dates each on ``TIME_PERIOD_SHARE`` of the rows or more
    (a period, such as the week of each row), in a dataset of ``TIME_DATE_ROWS`` rows or more:
    the column that may order the rows in time, which ``time_column`` can use (its name and its
    dates); else None. A column of birth dates or of dates over more than ``TIME_DATE_MAX_DAYS``
    days is left out. Each candidate is read whole."""
    if dataset.n_rows < TIME_DATE_ROWS:
        return None
    for col in profile.columns:
        if (
            col.name == target
            or col.kind != "datetime"
            or col.missing_rate > 0
            or col.n_unique < 2
            or not _is_plain(col.name)
            or _BIRTH_NAME.search(col.name)
        ):
            continue
        values = ingest.read_dataset(ctx.storage, dataset, [col.name])[col.name]
        dates = parse_datetimes(values)  # as the engine reads a time column (``_order_codes``)
        if dates.isna().any() or dates.nunique() < 2:
            continue
        days = (dates.max() - dates.min()).days
        if days > TIME_DATE_MAX_DAYS:
            continue
        if dates.nunique() >= TIME_DATE_VALUES and days >= TIME_DATE_DAYS:
            return col.name, dates
        if dates.value_counts(normalize=True).min() >= TIME_PERIOD_SHARE:
            return col.name, dates
    return None


# A table of series: a key of one or two columns that, with the date column, is unique on 99% of the
# rows (``PANEL_DUPLICATES``), with ``PANEL_ROWS`` rows or more for each series on average, and
# series that cover at least half of the dates between them (``PANEL_COVERAGE``: a regular panel
# of stores by weeks, not random times of events) and at least ``PANEL_MIN_SERIES`` of them.
# Columns of at most ``PANEL_KEY_VALUES`` values;
# a column of the calendar (named hour, month, weekday... or one of those parts of the dates) is no
# series.
PANEL_KEY_VALUES = 5000
PANEL_MIN_SERIES = 5
PANEL_ROWS = 20
PANEL_DUPLICATES = 0.01
PANEL_COVERAGE = 0.5
PANEL_MAX_KEYS = 8  # candidate columns read
PANEL_MAX_ROWS = 500_000  # rows of a dataset up to which the check reads its candidate columns
_CALENDAR_FOLLOWERS = {
    "of",
    "in",
    "no",
    "num",
    "number",
    "idx",
    "index",
    "id",
}  # month_of_year, week_no
_NAME_TOKENS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+")
_CALENDAR_WORDS = {
    *("hour", "hours", "hr", "hrs", "month", "months", "mon", "week", "weeks"),
    *("weekday", "weekdays", "dow", "wday", "quarter"),
    *("dayofweek", "dayofmonth", "dayofyear", "weekofyear", "monthofyear"),
}


def panel_series(
    ctx: ToolContext,
    dataset: Dataset,
    profile: DatasetProfile,
    target: str,
    date: tuple[str, pd.Series],
) -> tuple[tuple[str, ...], str] | None:
    """``(key columns, date column)`` when the rows of ``dataset`` look like a panel of series: the
    column of dates ``date`` (its name and its dates, as ``date_time_column`` found them) sits
    next to a key of one or two columns (``panel_key``), for a dataset of at most
    ``PANEL_MAX_ROWS`` rows (the candidates are read whole); else None."""
    if dataset.n_rows > PANEL_MAX_ROWS:
        return None
    names = panel_key_columns(profile, target, date[0])
    if not names:
        return None
    frame = ingest.read_dataset(ctx.storage, dataset, names)
    key = panel_key(frame, date[1].reset_index(drop=True))
    return (key, date[0]) if key else None


def _calendar_like(col: ColumnProfile) -> bool:
    """Whether the name of ``col`` says it is a part of the calendar: its last word is one of
    ``_CALENDAR_WORDS`` (``hour``, ``pickupHour``, ``order_month``), or it starts with one followed
    by ``of``, ``in``, ``no``, ``num``, ``idx``... (``hour_of_day``, ``week_no``), or it is
    ``day_of_...``. Words are whole: ``monitor_id`` and ``hr_dept`` are not."""
    words = [w.lower() for w in _NAME_TOKENS.findall(col.name)]
    if not words:
        return False
    return (
        words[-1] in _CALENDAR_WORDS
        or (len(words) >= 2 and words[0] in _CALENDAR_WORDS and words[1] in _CALENDAR_FOLLOWERS)
        or words[:2] == ["day", "of"]
    )


def panel_key_columns(profile: DatasetProfile, target: str, date: str) -> list[str]:
    """The columns of ``profile`` that may be a series key: plain-named, other than the target and
    the date, of 2 to ``PANEL_KEY_VALUES`` values with ``PANEL_ROWS`` rows each on average, not a
    part of the calendar; at most ``PANEL_MAX_KEYS``, those of fewest values first."""
    found = [
        col
        for col in profile.columns
        if col.name not in (target, date)
        and col.kind in ("numeric", "categorical", "text", "id")
        and 2 <= col.n_unique <= PANEL_KEY_VALUES
        and profile.n_rows >= PANEL_ROWS * col.n_unique
        and _is_plain(col.name)
        and not _calendar_like(col)
    ]
    return [col.name for col in sorted(found, key=lambda col: col.n_unique)[:PANEL_MAX_KEYS]]


def panel_key(frame: pd.DataFrame, dates: pd.Series) -> tuple[str, ...] | None:
    """The one or two columns of ``frame`` (the key candidates, as long as ``dates``) whose
    combination with ``dates`` is unique on all but ``PANEL_DUPLICATES`` of the rows, with
    ``PANEL_ROWS`` rows or more for each value on average and series that cover at least
    ``PANEL_COVERAGE`` of the dates between them; one column before two; else None."""
    n, days = len(frame), dates.nunique()
    if n == 0 or days == 0:
        return None
    parts = [  # a column that is one of these parts of the dates gives no series
        dates.dt.hour, dates.dt.day, dates.dt.month, dates.dt.day_of_week, dates.dt.quarter,
        dates.dt.isocalendar().week, dates.dt.year,
    ]  # fmt: skip
    own = [pd.factorize(part)[0] for part in parts]
    frame = frame.loc[
        :,
        [
            c
            for c in frame.columns
            if not any(
                len(np.unique(pd.factorize(frame[c])[0] * (n + 1) + code))
                == frame[c].nunique()
                == len(np.unique(code))
                for code in own
            )
        ],
    ]
    day = pd.factorize(dates)[0]
    codes = {c: pd.factorize(frame[c])[0].astype(np.int64) for c in frame.columns}

    def regular(*names: str) -> bool:
        key = np.zeros(n, dtype=np.int64)
        for name in names:
            key = key * (codes[name].max() + 2) + codes[name] + 1
        series = len(np.unique(key))
        if (
            series < PANEL_MIN_SERIES
            or n / series < PANEL_ROWS
            or n / (series * days) < PANEL_COVERAGE
        ):
            return False
        both = key * (days + 1) + day
        return 1 - len(np.unique(both)) / n < PANEL_DUPLICATES

    for name in frame.columns:
        if regular(name):
            return (name,)
    for first, second in itertools.combinations(frame.columns, 2):
        if regular(first, second):
            return (first, second)
    return None


@dataclasses.dataclass(frozen=True)
class Proposal:
    """What a training proposal rests on, with the dataset's raw column names."""

    task: str  # inferred from the whole target column
    profile: DatasetProfile  # of the columns read, profiled with the target
    target: ColumnProfile
    ignore: list[ColumnProfile]  # id and constant columns other than the target
    y: pd.Series  # the whole target column


def propose(
    storage,
    dataset: Dataset,
    target: str,
    columns: list[str],
    sample_rows: int = _SAMPLE_ROWS,
    *,
    profile: DatasetProfile | None = None,
    check: LeakCheck | None = None,
    task: str | None = None,
) -> Proposal:
    """Profile ``columns`` (and ``target``) of ``dataset`` and infer the task: the rules the
    assistant's ``propose_training_config`` and the EasyML analysis screen share.

    ``profile``: a profile without target of the same sample (``sample_profile``), so only
    the target's leak suspects are computed here. ``check`` and ``task``: this target's leak
    check and task from an earlier proposal with that profile; then neither is recomputed.
    """
    read = columns if target in columns else [*columns, target]
    if profile is None:
        frame = ingest.read_dataset_runs(storage, dataset, sample_rows, read)
        profile = profile_dataset(frame, target, sample_rows=sample_rows)
    else:
        if check is None:  # the sample is read only for the leak check
            frame = ingest.read_dataset_runs(storage, dataset, sample_rows, read)
            check = leak_check(frame, profile.columns, target)
        profile = dataclasses.replace(
            profile,
            leak_suspects=check.suspects,
            leak_partial=check.partial,
            derived=check.derived,
            derived_cut=check.derived_cut,
            paired=check.paired,
            paired_cut=check.paired_cut,
            products=check.products,
            products_cut=check.products_cut,
        )
    # the whole target column (one column) decides the task, not a sample
    y = ingest.read_dataset(storage, dataset, [target])[target]
    if task is None:
        task = infer_task(y)
    listed = set(columns)
    # A column that holds one value in a sample of the rows may vary in the rest (a rare count in
    # a table of sparse counts): only a column that is constant in every row is proposed to leave
    # out. Training leaves such columns out itself.
    whole = profile.n_rows >= dataset.n_rows
    ignore = [
        col
        for col in profile.columns
        if col.name != target
        and col.name in listed
        and (col.kind == "id" or (col.kind == "constant" and whole))
    ]
    return Proposal(task, profile, next(c for c in profile.columns if c.name == target), ignore, y)


def sample_profile(
    storage, dataset: Dataset, columns: list[str], sample_rows: int = _SAMPLE_ROWS
) -> DatasetProfile:
    """The target-independent profile of the sample ``propose`` reads (pass it as its
    ``profile``)."""
    frame = ingest.read_dataset_runs(storage, dataset, sample_rows, columns)
    return profile_dataset(frame, sample_rows=sample_rows)


_MAX_ABSENT_SHOWN = 5  # columns named by the warning that the test data lacks, the rest counted
# A column that the test data has but holds no value in cannot be used at prediction time, any
# more than one it lacks. It is looked for among the columns whose train rows hold values (more
# than EMPTY_TRAIN_MAX_MISSING of them missing is a column that is empty anyway), in a test dataset
# of at least EMPTY_TEST_MIN_ROWS rows. The file's metadata counts the missing values exactly, so
# no data is read unless it cannot say.
EMPTY_TRAIN_MAX_MISSING = 0.9
EMPTY_TEST_MIN_ROWS = 20


def _warning(code: str, message: str, **params) -> dict:
    """A proposal's warning: ``message`` is English for the model; the card translates the
    ``code`` with its ``params``."""
    return {"code": code, "message": message, "params": params}


# The warnings that name classes of the target, which are cell values: the message without them.
_LABEL_WARNINGS = {
    "single_row_class": (
        "the target has classes of only 1 row ({n} in all), which training refuses: each class "
        "needs at least 2 rows. Remove those rows first"
    ),
    "group_one_value_class": (
        "with group_column '{group}', training refuses to run because of classes of the target "
        "that each occur under one value of it only ({n} in all)"
    ),
    "cost_class": (
        "decision 'cost': a miss (the class listed last given the other) costs {miss} and a "
        "false alarm {alarm}; check that the classes are the right way round"
    ),
}


def _without_labels(warning: dict) -> dict:
    """``warning`` with counts in place of class labels, for where no cell values may go."""
    message = _LABEL_WARNINGS.get(warning["code"])
    if message is None:
        return warning
    params = {k: v for k, v in warning["params"].items() if k in ("n", "group", "miss", "alarm")}
    return _warning(warning["code"], message.format(**params), **params)


def _metric_for(name, y: pd.Series, task: str, survival: bool = False) -> str:
    """The metric ``name`` the user's goal names, if it fits the task and the target."""
    name = str(name).lower()
    if name == "auto":
        return name
    y = y.dropna()
    numbers = y.to_numpy(dtype=float) if task == "regression" else np.zeros(1, dtype=int)
    classes = int(y.nunique()) if task == "classification" else 0
    try:
        name = metrics.resolve(name, task, "sort_metric", survival=survival)
        metrics.check(name, numbers, classes, "sort_metric")
    except ConfigError as e:
        raise ToolError(clean_text(e, _MESSAGE_CHARS)) from None
    return name


def _time_order_works(ctx: ToolContext, dataset: Dataset, column: str, found: Proposal) -> bool:
    """Whether the engine could validate in the order of ``column``: it has no missing value
    in the whole dataset and, with a classification target, each class has a row before the
    later parts (``make_time_folds``)."""
    return _order_works(found, ingest.read_dataset(ctx.storage, dataset, [column])[column])


def _order_works(found: Proposal, order: pd.Series) -> bool:
    """``_time_order_works`` for the values ``order`` (dates, parsed) themselves."""
    if order.isna().any():
        return False
    if found.task != "classification":
        return True
    try:
        y, _, nfolds = validate_target(found.y, found.task, TrainConfig.nfolds)
        make_time_folds(pd.factorize(order, sort=True)[0], y, found.task, nfolds)
    except ConfigError:
        return False
    return True


def _group_order_works(
    ctx: ToolContext, dataset: Dataset, found: Proposal, order: pd.Series, group: str
) -> bool:
    """``_order_works`` with ``group`` as the group column too: training places a group by its
    last row, so groups that all end at the same time leave nothing to validate on."""
    if not _order_works(found, order):
        return False
    groups = ingest.read_dataset(ctx.storage, dataset, [group])[group]
    try:
        y, _, nfolds = validate_target(found.y, found.task, TrainConfig.nfolds)
        codes = pd.factorize(groups, use_na_sentinel=False)[0]
        make_time_folds(pd.factorize(order, sort=True)[0], y, found.task, nfolds, codes)
    except ConfigError:
        return False
    return True


def absent_from_test(
    conn,
    dataset: Dataset,
    features: list[str],
    kinds: tuple[DatasetType, ...] = (DatasetType.TEST, DatasetType.PREDICT),
    keys: frozenset[str] = frozenset(),
) -> list[str]:
    """The ``features`` that no dataset of the project of one of ``kinds`` (test or predict) has.
    Predicting needs every column the model learned from, under its exact name, so a column one
    of those datasets has is not reported. A dataset that has none of the columns is another
    table, not the data to predict, and is not compared, unless every column it has is one of
    ``keys``: the rows to predict given by their key alone, whose other columns come from the
    joins that made the dataset (the caller passes its columns other than the target)."""
    if dataset.type != DatasetType.TRAIN:
        return []
    later = [
        have
        for other in projects.list_datasets(conn, dataset.project_id)
        if other.type in kinds
        and (have := {name for name, _ in other.schema})
        and (have.intersection(features) or have <= keys)
    ]
    return [n for n in features if not any(n in have for have in later)] if later else []


def empty_in_test(
    storage, conn, dataset: Dataset, features: list[str], profile: DatasetProfile
) -> list[str]:
    """The ``features`` that the test datasets of the project have but hold no value in, while the
    train rows hold values (``profile`` is the train profile). A column that any test dataset holds
    a value in is not reported, nor is one a test dataset has too few rows to tell
    (``EMPTY_TEST_MIN_ROWS``). Only test datasets that share a column with the train dataset are
    read, and of them only the file's metadata unless it cannot say (``_empty_columns``)."""
    if dataset.type != DatasetType.TRAIN:
        return []
    missing = {c.name: c.missing_rate for c in profile.columns}
    candidates = [n for n in features if missing.get(n, 1.0) <= EMPTY_TRAIN_MAX_MISSING]
    tests = [
        other
        for other in projects.list_datasets(conn, dataset.project_id)
        if other.type == DatasetType.TEST
        and {name for name, _ in other.schema}.intersection(features)
    ]
    seen: set[str] = set()
    filled: set[str] = set()
    for other in tests:
        have = {name for name, _ in other.schema}
        read = [n for n in candidates if n in have]
        if not read:
            continue
        seen.update(read)
        rows, empty = _empty_columns(storage, other, read)
        if rows < EMPTY_TEST_MIN_ROWS:
            filled.update(read)  # too few rows to say the column is empty
            continue
        filled.update(n for n in read if not empty[n])
    return [n for n in candidates if n in seen and n not in filled]


def _empty_columns(storage, dataset: Dataset, columns: list[str]) -> tuple[int, dict[str, bool]]:
    """(the rows of ``dataset``, and whether each of ``columns`` holds no value in any row). The
    file's metadata says, exactly; a column it cannot say of is decided on a sample of the rows."""
    rows, said = ingest.dataset_row_count_and_empty_columns(storage, dataset, columns)
    unsure = [n for n in columns if said.get(n) is None]
    if unsure and rows >= EMPTY_TEST_MIN_ROWS:
        sample = ingest.read_dataset_runs(
            storage, dataset, min(_SAMPLE_ROWS, _PROPOSE_CELLS // len(unsure)), unsure
        )
        has_value = sample.notna().any()
        said |= {n: not bool(has_value[n]) for n in unsure}
    return rows, {n: bool(said.get(n)) for n in columns}


def _columns_empty_in_test(empty: list[str]) -> dict | None:
    """The warning for the columns the test data holds no value in that the proposal could not
    list, or None."""
    if not empty:
        return None
    shown = ", ".join(clean_text(n) for n in empty[:_MAX_ABSENT_SHOWN])
    if len(empty) <= _MAX_ABSENT_SHOWN:
        return _warning(
            "columns_empty_in_test",
            f"the test data of this project holds no value in the columns {shown}; a model "
            "that learns from them has nothing to predict with, so leave these columns out of "
            "the training",
            columns=shown,
        )
    more = len(empty) - _MAX_ABSENT_SHOWN
    return _warning(
        "columns_empty_in_test_more",
        f"the test data of this project holds no value in the columns {shown} and {more} more; "
        "a model that learns from them has nothing to predict with, so leave these columns "
        "out of the training",
        columns=shown,
        more=more,
    )


# Columns named like the target with another number (s1..s5 beside s2, label_3 beside label_1)
# and holding values like its own are other answers of the same question: the labels of a
# multi-label or multi-output table, which the rows to predict do not have.
_INDEXED_NAME = re.compile(r"^(.*?[^\W\d_]|.*?[^\W\d_][_\-. ])(\d+)$")
SIBLING_RANGE_SLACK = 0.5  # of the target's range a sibling's lowest and highest may lie beyond it
# Other answers named apart (grades of one text on several measures) are told by their values:
# a target of SIBLING_VALUES values, another column holding only values the target holds and at
# least SIBLING_SHARE of them, and moving with it (|r| at least SIBLING_R). On the local tables'
# real targets of 3 to 20 values this found the 5 other scores of each of 6 scores (r 0.64 to
# 0.74) and nothing else; a column of the same scale that is an input is the risk, so it warns.
SIBLING_VALUES = (3, 20)
SIBLING_SHARE = 0.8
SIBLING_R = 0.5


def sibling_targets(profile: DatasetProfile, target: str) -> list[str]:
    """The other columns whose names are the target's with another trailing number (the same
    stem and separator) and whose values are alike: both numbers within about the target's range
    (``SIBLING_RANGE_SLACK``), or both categories of the same values."""
    match = _INDEXED_NAME.match(target)
    columns = {c.name: c for c in profile.columns}
    if match is None or target not in columns:
        return []
    named = re.compile(rf"^{re.escape(match[1])}\d+$")
    own = columns[target]
    return [
        c.name
        for c in profile.columns
        if c.name != target and named.match(c.name) and _alike(own, c)
    ]


def valued_siblings(
    storage, dataset: Dataset, profile: DatasetProfile, target: str, rows: int
) -> list[str]:
    """The other columns that hold the target's values (only values it holds, at least
    ``SIBLING_SHARE`` of them; a target of ``SIBLING_VALUES`` values) and move with it (|r| at
    least ``SIBLING_R``: the Pearson correlation of numbers, or of the categories' places in the
    target's sorted values), on the sample the proposal reads; whatever their names."""
    columns = {c.name: c for c in profile.columns}
    own = columns.get(target)
    low, high = SIBLING_VALUES
    if own is None or not low <= own.n_unique <= high:
        return []
    candidates = [
        c.name
        for c in profile.columns
        if c.name != target
        and c.kind in ("numeric", "categorical")
        and SIBLING_SHARE * own.n_unique <= c.n_unique <= own.n_unique
    ]
    if not candidates:
        return []
    frame = ingest.read_dataset_runs(storage, dataset, rows, [*candidates, target])
    t = frame[target]
    numeric = pd.api.types.is_numeric_dtype(t)
    values = set(t.dropna().tolist() if numeric else t.dropna().astype(str))
    places = {v: i for i, v in enumerate(sorted(values))}
    found = []
    for name in candidates:
        s = frame[name]
        if numeric != pd.api.types.is_numeric_dtype(s):
            continue
        own_values = set(s.dropna().tolist() if numeric else s.dropna().astype(str))
        if not own_values <= values or len(own_values) < SIBLING_SHARE * len(values):
            continue
        if numeric:
            pair = pd.concat([s.astype(float), t.astype(float)], axis=1).dropna()
        else:
            coded = [s.astype(str).map(places), t.astype(str).map(places)]
            pair = pd.concat(coded, axis=1).dropna()
        if len(pair) > 2 and abs(pair.corr().iloc[0, 1]) >= SIBLING_R:
            found.append(name)
    return found


def _alike(target: ColumnProfile, other: ColumnProfile) -> bool:
    if target.stats and other.stats:  # numbers, or categories coded as numbers
        low, high = target.stats["min"], target.stats["max"]
        slack = SIBLING_RANGE_SLACK * max(high - low, 1e-12)
        return low - slack <= other.stats["min"] and other.stats["max"] <= high + slack
    if target.kind == other.kind == "categorical" and target.top_values and other.top_values:
        return {v for v, _ in target.top_values} == {v for v, _ in other.top_values}
    return False


def _sibling_warning(target: str, siblings: list[str]) -> dict | None:
    if not siblings:
        return None
    name = clean_text(target)
    shown = ", ".join(clean_text(n) for n in siblings[:_MAX_ABSENT_SHOWN])
    more = len(siblings) - _MAX_ABSENT_SHOWN
    tail = f" and {more} more" if more > 0 else ""
    params = {"target": name, "columns": shown} | ({"more": more} if more > 0 else {})
    return _warning(
        "sibling_targets_more" if more > 0 else "sibling_targets",
        f"the columns {shown}{tail} hold values like those of '{name}' (named like it with "
        "another number, or on its values and moving with it): they look like other answers of "
        "the same question, which the rows to predict will not have. If so, add them to "
        "ignored_columns (training on them scores well in validation and badly on new rows)",
        **params,
    )


# What the warning asks of a reader who can decide by looking (a client that trains and predicts in
# one command leaves it out and keeps the rest).
SHIFT_ADVICE = (
    "Check how those columns differ, and leave out one that differs for a reason that will not "
    "hold when predicting"
)


def shift_from_training(
    storage, conn, dataset: Dataset, profile, features: list[str], group: str | None = None
) -> tuple[float, list[str], list[str]] | None:
    """``(AUC, the columns it relies on most, the columns left out)`` of a classifier telling the
    rows of the project's test and predict datasets from the training rows, over the
    ``features`` that are numbers or categories (dates are left to the time checks, prose and ids
    out). The datasets that hold all of them are compared; failing those, every dataset that holds
    some, over the ones they all hold: the rest (the summaries of a join the test data is still to
    be joined with, say) are left out. A dataset that holds none of them is another table and not
    compared. None when not judged. With ``group`` (the proposed
    group column, whose test values are other ones), the classifier's folds keep the rows of a
    group together: a value that is the same on every row of a group would otherwise let it
    recognize the training groups, and tell any other groups apart however alike they are."""
    kinds = {c.name: c.kind for c in profile.columns}
    compared = [n for n in features if kinds.get(n) in ("numeric", "categorical")]
    held = [
        (other, {n for n, _ in other.schema})
        for other in projects.list_datasets(conn, dataset.project_id)
        if other.type in (DatasetType.TEST, DatasetType.PREDICT)
    ]
    full = [other for other, names in held if set(compared) <= names]
    held = [(other, names) for other, names in held if names & set(compared)]
    if full:  # the datasets that hold every column, as they are
        later, columns = full, compared
    else:
        later = [other for other, _ in held]
        columns = [n for n in compared if all(n in names for _, names in held)]
    absent = [n for n in compared if n not in columns]
    if dataset.type != DatasetType.TRAIN or not later or not columns:
        return None
    columns, side = sample_of(columns, SHIFT_MAX_COLUMNS)
    keyed = group is not None and group not in columns and group in {n for n, _ in dataset.schema}
    read = [*columns, group] if keyed else columns
    train = ingest.read_dataset_spread(storage, dataset, side, read)
    rows = max(side // len(later), 1)
    test = pd.concat(
        [
            ingest.read_dataset_spread(
                storage, other, rows, read if group in {n for n, _ in other.schema} else columns
            )
            for other in later
        ],
        ignore_index=True,
    )
    numeric = {n for n in columns if kinds[n] == "numeric"}
    found = separation(train, test, columns, numeric=numeric, group=group)
    return None if found is None else (*found, absent)


def _shift_warning(found: tuple[float, list[str], list[str]] | None) -> dict | None:
    if found is None or found[0] < SHIFT_AUC or not found[1]:
        return None
    auc, columns, absent = found
    shown = ", ".join(f"'{clean_text(n)}'" for n in columns)
    if not absent:
        return _warning(
            "test_shift",
            f"the rows of the test or predict data can be told from the training rows (AUC "
            f"{auc:.2f}), most by {shown}: the validation score may not hold on them. "
            f"{SHIFT_ADVICE}",
            auc=f"{auc:.2f}",
            columns=shown,
        )
    named = ", ".join(f"'{clean_text(n)}'" for n in absent[:_MAX_ABSENT_SHOWN])
    told = (
        f"the rows of the test or predict data can be told from the training rows (AUC "
        f"{auc:.2f}), most by {shown}: the validation score may not hold on them. {SHIFT_ADVICE}"
    )
    if len(absent) <= _MAX_ABSENT_SHOWN:
        return _warning(
            "test_shift_without",
            f"{told}. The test or predict data lacks {named}, so those were not compared",
            auc=f"{auc:.2f}",
            columns=shown,
            absent=named,
        )
    more = len(absent) - _MAX_ABSENT_SHOWN
    return _warning(
        "test_shift_without_more",
        f"{told}. The test or predict data lacks {named} and {more} more, so those were not "
        "compared",
        auc=f"{auc:.2f}",
        columns=shown,
        absent=named,
        more=more,
    )


def _make_room(
    ignored: list[str],
    suggestions: list[dict],
    left_out: list[str],
    constants: set[str],
    wanted: int,
) -> None:
    """Moves constant columns from the end of ``ignored`` to ``left_out`` until ``wanted`` more
    columns fit under the cap. Training leaves a constant column out itself, so it gives way to a
    column that would else stay in the training and be missing from the data to predict."""
    over = len(ignored) + wanted - _MAX_IGNORED_LISTED
    if over <= 0:
        return
    moved = [n for n in reversed(ignored) if n in constants][:over]
    gone = set(moved)
    ignored[:] = [n for n in ignored if n not in gone]
    names = {clean_text(n) for n in gone}
    suggestions[:] = [
        item for item in suggestions if not (item["code"] == "constant" and item["column"] in names)
    ]
    left_out.extend(moved)


def _columns_not_in_test(absent: list[str]) -> dict | None:
    """The warning for the columns the model would learn from that no test or predict dataset of
    the project has, or None."""
    if not absent:
        return None
    shown = ", ".join(clean_text(n) for n in absent[:_MAX_ABSENT_SHOWN])
    if len(absent) <= _MAX_ABSENT_SHOWN:
        return _warning(
            "columns_not_in_test",
            f"the test or predict data of this project lacks the columns {shown}; predicting "
            "needs every column the model learns from, so leave these columns out of the "
            "training, or add them to the test data",
            columns=shown,
        )
    more = len(absent) - _MAX_ABSENT_SHOWN
    return _warning(
        "columns_not_in_test_more",
        f"the test or predict data of this project lacks the columns {shown} and {more} more; "
        "predicting needs every column the model learns from, so leave these columns out of "
        "the training, or add them to the test data",
        columns=shown,
        more=more,
    )


def _joins_of(ctx: ToolContext, dataset: Dataset) -> list[tuple[Dataset, str, list[str]]]:
    """The Join jobs that made the dataset, the last one first, as ``(dataset it added, key,
    columns it added)``; the key reads ``User = PersonNo`` when the two sides name it apart.
    Through a dataset another module made (a column added with Calc after the join), the one it
    was made from."""
    joins = []
    made, seen = dataset, set()
    while made.id not in seen:
        seen.add(made.id)
        if (job := store.join_of(ctx.conn, made.id)) is None:
            source = store.made_from(ctx.conn, made.id)
            try:
                made = projects.get_dataset(ctx.conn, source) if source is not None else None
            except DatasetNotFound:
                made = None
            if made is None:
                break
            continue
        params = job.payload["params"]
        try:
            base = projects.get_dataset(ctx.conn, job.payload["dataset_id"])
            other = projects.get_dataset(ctx.conn, params["other_dataset_id"])
        except DatasetNotFound:  # deleted since: the columns cannot be told apart any more
            break
        keys = params.get("keys") or [params.get("key")]
        other_keys = params.get("other_keys") or [params.get("other_key")]
        key = ", ".join(
            k if not o or o == k else f"{k} = {o}" for k, o in zip(keys, other_keys, strict=False)
        )
        had = {n for n, _ in base.schema}
        joins.append((other, key, [n for n, _ in made.schema if n not in had]))
        made = base
    return joins


def _joined_columns_not_in_test(other: Dataset, key: str, absent: list[str]) -> dict:
    """The warning for columns the test or predict data lacks that a join added to the training
    data: the test data is to be joined the same way."""
    shown = ", ".join(clean_text(n) for n in absent[:_MAX_ABSENT_SHOWN])
    name, key = clean_text(other.name), clean_text(key)
    more = len(absent) - _MAX_ABSENT_SHOWN
    listed = f"{shown} and {more} more" if more > 0 else shown
    return _warning(
        "joined_columns_not_in_test_more" if more > 0 else "joined_columns_not_in_test",
        f"the test or predict data of this project lacks the columns {listed}, which the join "
        f"with dataset '{name}' (key {key}) added to the training data; join the test or "
        "predict data with it the same way before predicting, or leave these columns out of "
        "the training",
        columns=shown,
        dataset=name,
        key=key,
        **({"more": more} if more > 0 else {}),
    )


def _event_column(ctx, dataset, names, target, found, asked) -> str | None:
    """The ``event_column`` the user asked for, checked: another plain column of 0 and 1 (1: the
    event happened), for a target that is a number of 0 or more (the time to the event)."""
    if asked is None:
        return None
    event = _resolve_column(names, asked)
    if event == target or not _is_plain(event):
        raise ToolError("event_column must be a plain-text column other than the target")
    y = found.y.dropna()
    if (
        found.task != "regression"
        or not pd.api.types.is_numeric_dtype(y)
        or (len(y) and float(y.min()) < 0)
    ):
        raise ToolError("event_column needs a target that is a number of 0 or more: the time")
    flags = ingest.read_dataset(ctx.storage, dataset, [event])[event]
    try:  # the engine's own check: only 0 or 1 (no missing value), and one event at least
        _event_flags(flags, event, found.y.to_numpy(dtype=float, na_value=0.0))
    except ConfigError as e:
        raise ToolError(clean_text(e, _MESSAGE_CHARS)) from None
    return event


# the warning of a target that two number columns compute, by its operation
_COMPUTED_TARGETS = {
    "*": ("leak_product", "multiplied by", "times a fixed number"),
    "/": ("leak_ratio", "divided by", "times a fixed number"),
    "+": ("leak_sum", "plus", "plus a fixed number"),
    "-": ("leak_difference", "minus", "plus a fixed number"),
}


def _propose_training_config(ctx: ToolContext, args: dict) -> dict:
    dataset = _dataset(ctx, args["dataset_id"])
    names = [name for name, _ in dataset.schema]
    target = _resolve_column(names, args["target"])
    if not _is_plain(target):
        raise ToolError("the target column name is not plain text and cannot be proposed")
    columns = names[:_PROPOSE_MAX_COLUMNS]
    rows = min(_SAMPLE_ROWS, _PROPOSE_CELLS // max(1, len(columns)))
    found = propose(ctx.storage, dataset, target, columns, rows)
    # the rounded kappa is a score of a regression: the numbers it is asked for are ratings,
    # not the names of classes, however few they are
    if (
        str(args.get("sort_metric", "")).lower() == "rounded_qwk"
        and found.task == "classification"
        and pd.api.types.is_numeric_dtype(found.y)
        and not pd.api.types.is_bool_dtype(found.y)
        and found.y.nunique() > 2
    ):
        found = dataclasses.replace(found, task="regression")
    profile, task = found.profile, found.task
    event = _event_column(ctx, dataset, names, target, found, args.get("event_column"))

    warnings: list[dict] = []
    suggestions: list[dict] = []
    ignored: list[str] = []
    if dataset.type != DatasetType.TRAIN:
        warnings.append(
            _warning(
                "not_train",
                f"this is a {dataset.type.value} dataset; training needs a train dataset",
            )
        )
    if len(names) > _PROPOSE_MAX_COLUMNS:
        more = len(names) - _PROPOSE_MAX_COLUMNS
        warnings.append(
            _warning(
                "many_columns",
                f"only the first {_PROPOSE_MAX_COLUMNS:,} columns were examined; the id, "
                f"constant, leak, repeated id and time checks did not see the other {more:,}",
                n=f"{_PROPOSE_MAX_COLUMNS:,}",
                more=f"{more:,}",
            )
        )
    time_arg = None
    if "time_column" in args:
        time_arg = _resolve_column(names, args["time_column"])
        if time_arg == target or not _is_plain(time_arg):
            raise ToolError("time_column must be a plain-text column other than the target")
        try:  # as the engine reads it: numbers, or dates (text a date can be read from)
            order = _time_values(ingest.read_dataset(ctx.storage, dataset, [time_arg]), time_arg)
        except ConfigError as e:
            raise ToolError(clean_text(e, _MESSAGE_CHARS)) from None
        if not _order_works(found, order):
            raise ToolError(
                "time_column needs, for a classification, every class before the later parts "
                "when the rows are put in its order"
            )
    time_index = None if time_arg else time_index_column(profile, target, dataset.n_rows)
    if time_index is not None and (
        "group_column" in args  # the groups would have to end at several different times
        or not _is_plain(time_index.name)
        or not _time_order_works(ctx, dataset, time_index.name, found)
    ):
        time_index = None
    ignore = {col.name for col in found.ignore} - {
        time_index.name if time_index else None,
        time_arg,
        event,  # no input: an event on every row (no follow-up cut short) is no constant column
    }
    id_names = [c.name for c in profile.columns if c.name in ignore and c.kind == "id"]
    listed_ids = set(id_names[:_MAX_IGNORED_LISTED])
    unlisted_ids = len(id_names) - len(listed_ids)  # these stay in the training
    constant_room = _MAX_IGNORED_LISTED - len(listed_ids)
    left_out: list[str] = []  # columns of one value that training leaves out itself, not listed
    constant_names = {c.name for c in profile.columns if c.kind == "constant"}
    for col in profile.columns:
        if col.name == target:
            kind = "constant" if col.n_unique <= 1 else col.kind  # blanks do not make it vary
            if kind in ("id", "constant"):
                warnings.append(
                    _warning(
                        f"target_{kind}",
                        f"the target looks like a {kind} column; check the choice",
                    )
                )
            if col.missing_rate > 0:
                warnings.append(
                    _warning(
                        "target_missing",
                        "the target has missing values, which training refuses; remove those "
                        "rows with the Slice rows module and the condition "
                        f"'{clean_text(col.name)} is not empty'. The rows with an empty target "
                        "are usually the ones to predict: the condition "
                        f"'{clean_text(col.name)} is empty' gives them as a dataset to predict on",
                        column=clean_text(col.name),
                    )
                )
        elif col.name in ignore and col.kind == "constant" and constant_room <= 0:
            left_out.append(col.name)
        elif col.name in ignore and col.kind == "id" and col.name not in listed_ids:
            continue
        elif col.name in ignore:
            constant_room -= col.kind == "constant"
            suggestions.append(
                {"column": clean_text(col.name), "reason": f"{col.kind} column", "code": col.kind}
            )
            if _is_plain(col.name):
                ignored.append(col.name)
            else:
                column = clean_text(col.name)
                warnings.append(
                    _warning(
                        "column_not_plain",
                        f"column '{column}' is not plain text; ignore it by hand",
                        column=column,
                    )
                )
    if unlisted_ids:
        warnings.append(
            _warning(
                "ids_not_listed",
                f"{unlisted_ids:,} more columns look like ids and are not in ignored_columns, "
                "so training uses them; ignore them by hand if they name rows",
                n=f"{unlisted_ids:,}",
            )
        )
    if profile.derived is not None:
        derived = profile.derived
        column = clean_text(derived.column)
        keys = [clean_text(k) for k in derived.keys]
        named = ", ".join(f"'{k}'" for k in keys)
        params = {"column": column, "first": keys[0]}
        if len(keys) > 1:
            params["second"] = keys[1]
        warnings.append(
            _warning(
                "leak_derived" if len(keys) == 1 else "leak_derived_pair",
                f"the target looks like the number column '{column}' multiplied by a rate that "
                f"depends on {named}. If the rows to predict will not have them, add them to "
                "ignored_columns",
                **params,
            )
        )
    if profile.paired is not None:
        first, second = clean_text(profile.paired.first), clean_text(profile.paired.second)
        warnings.append(
            _warning(
                "leak_pair",
                f"the target looks fixed by the columns '{first}' and '{second}' together (each "
                "combination of their values has one target value). If the rows to predict will "
                "not have them, add them to ignored_columns",
                first=first,
                second=second,
            )
        )
    for product in profile.products:
        first, second = clean_text(product.first), clean_text(product.second)
        code, how, fixed = _COMPUTED_TARGETS[product.op]
        warnings.append(
            _warning(
                code,
                f"the target looks like the number column '{first}' {how} the number column "
                f"'{second}' ({fixed}) on the rows that have both. If the rows to "
                "predict will not have them, add them to ignored_columns",
                first=first,
                second=second,
            )
        )
    if profile.leak_partial:
        warnings.append(
            _warning("leak_partial", "the leak check ran out of time; some columns were not scored")
        )
    # the event, like the target, is no input: the rows to predict do not have it
    left_out_names = {target, *ignored, *left_out, *([event] if event else [])}
    features = [n for n in columns if n not in left_out_names]
    # the schemas are read, not the data: every column counts, also past the ones examined
    inputs = [n for n in names if n not in left_out_names]
    # Joined to its other columns, the dataset may be predicted for rows given by their key
    # alone; else a dataset of keys only is another table (or one not joined yet).
    joins = _joins_of(ctx, dataset)
    by_key = frozenset(n for n in names if n != target) if joins else frozenset()
    absent = absent_from_test(ctx.conn, dataset, inputs, keys=by_key)
    # A column that a test dataset lacks cannot be predicted from, so the proposal leaves it out.
    # A predict dataset may be the output of a batch prediction (with the columns of its input,
    # or some of them), so it only makes the warning. A column that another train dataset without
    # the target holds may have been added by a module to the train data and to the test data
    # alike (a join), so the test dataset is not the one to predict from. So may a column that a
    # Join added under a name of its own (age_mean, from a join that summarizes).
    lacking = absent_from_test(ctx.conn, dataset, inputs, (DatasetType.TEST,), by_key)
    elsewhere = {
        name
        for other in projects.list_datasets(ctx.conn, dataset.project_id)
        if other.type == DatasetType.TRAIN
        and other.id != dataset.id
        and target not in {n for n, _ in other.schema}
        for name, _ in other.schema
    } | {name for _, _, added in joins for name in added}
    # The list is shared with the ids and constants; constants give way, as training leaves them
    # out itself, so that no column the test data lacks stays in.
    candidates = [n for n in lacking if n not in elsewhere and _is_plain(n)]
    unusable = dict.fromkeys(candidates, "not in the test data")  # all, past the cap too
    _make_room(ignored, suggestions, left_out, constant_names, len(candidates))
    room = max(_MAX_IGNORED_LISTED - len(ignored), 0)
    left_out_here = candidates[:room]
    for name in left_out_here:
        suggestions.append(
            {"column": clean_text(name), "reason": "not in the test data", "code": "not_in_test"}
        )
        ignored.append(name)
    unexplained = [n for n in absent if n not in set(left_out_here)]
    # columns a join added: the test data is to be joined the same way
    for other, key, added in joins if unexplained else []:
        if joined := [n for n in unexplained if n in set(added)]:
            warnings.append(_joined_columns_not_in_test(other, key, joined))
            unexplained = [n for n in unexplained if n not in set(joined)]
    if warning := _columns_not_in_test(unexplained):
        warnings.append(warning)
    # Without test or predict data the proposal cannot see that the siblings will be missing.
    if not any(
        other.type in (DatasetType.TEST, DatasetType.PREDICT)
        for other in projects.list_datasets(ctx.conn, dataset.project_id)
    ):
        named = sibling_targets(profile, target)
        valued = valued_siblings(ctx.storage, dataset, profile, target, rows)
        siblings = [n for n in dict.fromkeys([*named, *valued]) if n not in ignored]
        if warning := _sibling_warning(target, siblings):
            warnings.append(warning)
    # A column the test data has but leaves empty cannot be predicted from either. Only the test
    # datasets count (a predict dataset may hold the columns of a table not yet filled in). A
    # column another train dataset holds is kept, as above: it may have been added to the train and
    # the test data alike, so this test dataset is not necessarily the one to predict from, and the
    # proposal leaves out only what it is sure of.
    gone = {*left_out_here, *absent}
    empty = [
        n
        for n in empty_in_test(
            ctx.storage, ctx.conn, dataset, [n for n in features if n not in gone], profile
        )
        if n not in elsewhere
    ]
    candidates = [n for n in empty if _is_plain(n)]
    unusable |= dict.fromkeys(candidates, "empty in the test data")
    _make_room(ignored, suggestions, left_out, constant_names, len(candidates))
    room = max(_MAX_IGNORED_LISTED - len(ignored), 0)
    left_empty = candidates[:room]
    for name in left_empty:
        suggestions.append(
            {
                "column": clean_text(name),
                "reason": "empty in the test data",
                "code": "empty_in_test",
            }
        )
        ignored.append(name)
    if warning := _columns_empty_in_test([n for n in empty if n not in set(left_empty)]):
        warnings.append(warning)
    if left_out:
        warnings.append(
            _warning(
                "constants_left_out",
                f"{len(left_out):,} more columns hold one value on every row examined and are "
                "not listed in ignored_columns; training leaves such columns out itself",
                n=f"{len(left_out):,}",
            )
        )
    base = None
    if "base_column" in args:
        try:
            base = _resolve_column(columns, args["base_column"])
        except ToolError:
            raise ToolError("base_column is not a column of the dataset") from None
        if base == target or not _is_plain(base):
            raise ToolError("base_column must be a plain-text column other than the target")
    # A column the proposal leaves out (an id, not in the test data, ...) cannot leak, so it is
    # not warned of. A column that gives the target away exactly (the same values, or a value
    # that fixes the target) is left out too, as on the analysis page; one that only scores
    # high is warned of and stays in.
    near = []  # columns the target may stay near, which base_column would learn it from
    known = store.forecast_known(ctx.conn, dataset.id, target)  # not None: only these can leak
    for suspect in profile.leak_suspects:
        if suspect.column in set(ignored):
            continue
        name, reason = clean_text(suspect.column), clean_text(suspect.reason)
        code = leak_code(suspect.reason)
        if suspect.reason in SCORE_REASONS:  # a strong legitimate column can score as high
            if code == "leak_correlated" and _is_plain(suspect.column):
                if suspect.column == base:  # the user builds on it, knowing it
                    continue
                near.append(suspect.column)
            warnings.append(
                _warning(
                    code,
                    f"column '{name}': {reason} (score {_r(suspect.score)}); it may be a target "
                    "leak, so check that it is known at prediction time",
                    column=name,
                    score=_r(suspect.score),
                )
            )
            continue
        if known is not None and suspect.column not in known:
            continue
        reason = f"possible target leak: {reason}"
        suggestions.append({"column": name, "reason": reason, "code": code})
        warnings.append(_warning(code, f"column '{name}': {reason}", column=name))
        if _is_plain(suspect.column):  # however many ids are listed
            ignored.append(suspect.column)
    if base is None and event is None and found.task == "regression" and near:
        sample = ingest.read_dataset_runs(ctx.storage, dataset, rows, [target, *near])
        if column := _stays_near(sample, target, near):
            name = clean_text(column)
            warnings.append(
                _warning(
                    "base_column_hint",
                    f"the target stays near the column '{name}': if it is known for the rows to "
                    f"predict, base_column '{name}' learns the difference from it, which is "
                    "often more accurate. Propose again with base_column to set it",
                    column=name,
                )
            )
    if event is not None:
        # the event of a survival time is no input, nor a column that gives it away (1 - event,
        # the cause of the event): the rows to predict have neither
        examined = [c.name for c in profile.columns]
        sample = ingest.read_dataset_runs(
            ctx.storage, dataset, rows, examined if event in examined else [*examined, event]
        )
        for suspect in exact_suspects(sample, profile.columns, event, skip=(target,)):
            if suspect.column in set(ignored) or not _is_plain(suspect.column):
                continue
            name, flag = clean_text(suspect.column), clean_text(event)
            how = (
                "holds the same values"
                if suspect.reason == IDENTICAL
                else "has values that each come with one value of it"
            )
            reason = f"gives the event column '{flag}' away ({how})"
            suggestions.append({"column": name, "reason": reason, "code": "leak_event"})
            warnings.append(
                _warning(
                    "leak_event",
                    f"column '{name}' {reason}, so it is left out: the rows to predict will not "
                    "know whether the event happened",
                    column=name,
                    event=flag,
                )
            )
            ignored.append(suspect.column)
    # a target_transform named in the call is theirs; a sort_metric says how the user is scored,
    # and of those, smape and rmsle measure the error relative to the value, as the logarithm does
    named = str(args.get("sort_metric", "")).lower()
    skewness = target_skewness(found.y, task, named) if event is None and base is None else None
    relative = (
        skewness is not None and named in ("smape", "rmsle") and "target_transform" not in args
    )
    log1p = relative or (
        skewness is not None
        and skewness > LOG1P_SKEW
        and "target_transform" not in args
        and "sort_metric" not in args
    )
    if relative:
        warnings.append(
            _warning(
                "log1p_metric",
                f"the target is 0 or more and skewed, and {named.upper()} measures the error "
                "relative to "
                "the value, so target_transform is 'log1p': the models learn log(1 + value) and "
                "predict in the target's own units. To learn the values as they are, set "
                "target_transform to 'none'",
                metric=named.upper(),
            )
        )
    elif log1p:
        warnings.append(
            _warning(
                "log1p_target",
                f"the target is 0 or more and very skewed (skewness {skewness:.0f}), so "
                "target_transform is 'log1p': the models learn log(1 + value) and predict in the "
                "target's own units. The squared error (RMSE) can be larger with the logarithm, "
                "while MAE and RMSLE are smaller: to learn the values as they are, set "
                "target_transform to 'none' (or, if RMSE is the score, propose again with "
                "sort_metric 'rmse')",
                skew=f"{skewness:.0f}",
            )
        )
    elif skewness is not None and args.get("target_transform") != "log1p":
        warnings.append(
            _warning(
                "skewed_target",
                "the target is not negative and skewed; if the score is a relative error "
                "(such as RMSLE), target_transform 'log1p' may help",
            )
        )
    singles = single_row_classes(found.y, task)
    if singles:
        column = clean_text(target)
        named = [clean_text(label) for label in singles[:_SINGLE_ROW_NAMED]]
        condition = " & ".join(f"{column} != {_condition_value(label)}" for label in named)
        warnings.append(
            _warning(
                "single_row_class",
                f"these classes of the target have only 1 row each: {', '.join(named)} "
                f"({len(singles)} in all), which training refuses: each class needs at least 2 "
                "rows. Remove those rows with the Slice rows module and a condition such as "
                f"'{condition}'",
                n=len(singles),
                classes=", ".join(named),
                condition=condition,
            )
        )
    kept = found.y[~found.y.isin(singles)]  # the rarest class besides those
    if (share := rare_class_share(kept, task)) is not None:
        tiny = share < 0.001  # 0.0% would read as no row
        warnings.append(
            _warning(
                "rare_class",
                f"the rarest class is {'under 0.1%' if tiny else f'{share:.1%}'} of the rows; "
                "if the score treats every class alike (such as balanced accuracy or macro F1), "
                "decision 'balanced' may help; for a log loss averaged over the classes, "
                "sort_metric 'balanced_logloss' instead; for MCC or F1 of two classes, that "
                "sort_metric with decision 'tuned', which picks the threshold that suits it",
                share="<0.1" if tiny else f"{share * 100:.1f}",
            )
        )
    ordered = ordered_classes(found.y, task)
    if ordered is not None and str(args.get("sort_metric", "")).lower() != "qwk":
        low, high = ordered
        warnings.append(
            _warning(
                "ordered_classes",
                f"the classes are the whole numbers {low} to {high}; if their order matters (a "
                "rating scored by quadratic weighted kappa), sort_metric 'qwk' with decision "
                "'tuned' fits cut points on the expected class; sort_metric 'rounded_qwk', which "
                "proposes task 'regression', is the alternative",
                low=str(low),
                high=str(high),
            )
        )
    if (labels := integer_labels(found.y, task)) is not None:
        warnings.append(
            _warning(
                "integer_labels",
                f"the target is whole numbers with {labels[0]} values, each on at least "
                f"{labels[1]} rows; if they are classes (labels, not amounts), task "
                "'classification' predicts the class; the proposal reads them as a number",
                values=str(labels[0]),
                rows=f"{labels[1]:,}",
            )
        )
    if event is None and (candidate := survival_event_column(profile, target, found.y, task)):
        column = clean_text(candidate)
        warnings.append(
            _warning(
                "survival_event",
                f"the target looks like a time and '{column}' like whether the event happened "
                "(1) or the follow-up ended first (0): if so, event_column '{column}' lets the "
                "model learn from the times that were cut short (survival) and scores it by the "
                "concordance. Propose again with event_column to set it".replace(
                    "{column}", column
                ),
                column=column,
            )
        )
    overrides = {"sort_metric": recommended_metric(found.y, task)}
    if log1p:
        overrides["target_transform"] = "log1p"
    elif (  # the training learns it both ways and keeps the log where it clearly helps
        task == "regression"
        and event is None
        and base is None
        and skewness is not None  # the log search halves the time: only where the log evens out
        and "target_transform" not in args
        and str(args.get("sort_metric", "auto")).lower() in {"auto", *metrics.ORIGINAL_UNITS}
        and pd.api.types.is_numeric_dtype(found.y)
        and found.y.notna().any()
        and found.y.min() > -1
    ):
        overrides["target_transform"] = "auto"
        warnings.append(
            _warning(
                "target_transform_auto",
                "target_transform is 'auto': training runs its search twice, with the target as it "
                "is and as log(1 + value), each with half of the time, and keeps the model that "
                "scores clearly better in the target's own units (a gain of 3% or more). To "
                "learn the values as they are, set target_transform to 'none'",
            )
        )
    if event is not None:
        overrides["event_column"] = event
    if base is not None:  # the difference is ranked by an error in the target's units
        overrides |= {"base_column": base, "sort_metric": "auto"}
    overrides |= {
        k: args[k]
        for k in (
            "max_runtime_secs",
            "decision",
            "cost_miss",
            "cost_false_alarm",
            "target_transform",
            "sort_metric",
        )
        if k in args
    }
    hinted = None  # the column the repeated-id hint offers as group_column
    fresh: object = _NOT_ASKED  # new_values_column's answer, once asked
    if "group_column" in args:
        group = args["group_column"]
        try:
            group = _resolve_column(columns, group)
        except ToolError:
            raise ToolError("group_column is not a column of the dataset") from None
        if group == target or not _is_plain(group):
            raise ToolError("group_column must be a plain-text column other than the target")
        overrides["cv_group_column"] = group
    elif (
        repeated := repeated_id_choice(ctx.storage, ctx.conn, dataset, profile, target, rows)
    ) is not None and (
        # (a repeated column that is no group of the test's, in a table where another column is:
        # patients that are not in the training rows, beside a code that repeats)
        _groups_for_test(ctx, dataset, repeated, left_out_here, rows)
        or (fresh := new_values_column(ctx.storage, ctx.conn, dataset, profile, target, rows))
        is None
    ):
        column = clean_text(repeated.name)
        if repeated_values_in_test(ctx.storage, ctx.conn, dataset, repeated.name, rows):
            warnings.append(
                _warning(
                    "repeated_id_in_test",
                    f"column '{column}' repeats over rows, and almost every row of the test or "
                    "predict data of this project has a value the training rows hold too, so "
                    "shuffled validation matches how the model will be used; group_column would "
                    "validate on values the model has not seen and make the score look worse "
                    "than the test will give",
                    column=column,
                )
            )
        elif repeated.name in left_out_here:
            # The test data lacks the column, so its rows cannot be matched to the training rows
            # by it: they are about other values, as in the case below.
            overrides["cv_group_column"] = repeated.name
            warnings.append(
                _warning(
                    "group_column_not_in_test",
                    f"column '{column}' repeats over rows and the test data of this project lacks "
                    "it, so the test rows are about values the training rows may not hold; it is "
                    "proposed as group_column (and left out as a feature): the validation holds "
                    "out whole values. Leave group_column empty to validate on shuffled rows",
                    column=column,
                )
            )
        elif _is_plain(repeated.name) and other_values_in_test(
            ctx.storage, ctx.conn, dataset, repeated.name, rows
        ):
            overrides["cv_group_column"] = repeated.name
            warnings.append(_group_for_test_warning(column))
        else:
            warnings.append(
                _warning(
                    "repeated_id",
                    f"column '{column}' looks like an id that repeats over rows; if rows of one "
                    "value are related (the same customer, say), group_column keeps them "
                    "together in validation so the score is not too good",
                    column=column,
                )
            )
            hinted = repeated.name
    elif (
        fresh := (
            new_values_column(ctx.storage, ctx.conn, dataset, profile, target, rows)
            if fresh is _NOT_ASKED
            else fresh
        )
    ) is not None:
        # not an id, but the test rows are about values of it that no training row holds: as an
        # input it would read them as the rarest of its values, so it is left out too
        column = clean_text(fresh.name)
        overrides["cv_group_column"] = fresh.name
        if fresh.name not in ignored:
            ignored.append(fresh.name)
        suggestions.append(
            {"column": column, "reason": "new values in the test data", "code": "new_in_test"}
        )
        warnings.append(
            _warning(
                "group_column_new_values",
                f"column '{column}' repeats over rows, and almost no row of the test data of "
                "this project has a value the training rows hold, so it is proposed as "
                "group_column and left out as a feature: the validation holds out whole values, "
                "as the test data is made of other values, which the model would read as the "
                "rarest of the values it learned; leave group_column empty to validate on "
                "shuffled rows",
                column=column,
            )
        )
    elif (
        time_arg is None
        and time_index is None
        and (dated := _date_group_for_test(ctx, dataset, profile, target, rows)) is not None
    ):
        # the test rows are of other days between those of the training rows: whole days held out,
        # as the test is (a test after them is time_column's)
        column = clean_text(dated)
        overrides["cv_group_column"] = dated
        warnings.append(
            _warning(
                "group_column_dates_for_test",
                f"almost no row of the test data of this project has a date of column '{column}' "
                "that the training rows hold, though many fall within their span: the rows to "
                "predict are of other days, between those of the training rows. It is "
                "proposed as group_column, so the validation holds out whole days as the test "
                "does; it stays an input. Leave group_column empty to validate on shuffled rows",
                column=column,
            )
        )
    elif (
        task == "classification"
        and (tied := tied_values_column(ctx.storage, ctx.conn, dataset, profile, target, rows))
        is not None
    ):
        # rows that share a value of it and its answer may be copies: kept together, and still read
        column, figures = clean_text(tied[0]), tied[1]
        overrides["cv_group_column"] = tied[0]
        warnings.append(
            _warning(
                "tied_values",
                f"rows with the same value of column '{column}' nearly always have the same "
                f"answer ({figures['purity']:.0%} of its {figures['groups']} repeated values, "
                f"{figures['share']:.0%} of the rows), far more than chance and than values next "
                "to them: they may be copies of one thing (the same item or scene). Shuffled "
                "validation then scores too well, so it is proposed as group_column, which keeps "
                "them together; it stays an input (the training says so if the model leans on "
                "it). Leave group_column empty to validate on shuffled rows",
                column=column,
                purity=f"{figures['purity'] * 100:.0f}",
                groups=figures["groups"],
                share=f"{figures['share'] * 100:.0f}",
            )
        )
    group = overrides.get("cv_group_column") or hinted
    if group is not None and task == "classification" and _is_plain(group):
        values = ingest.read_dataset(ctx.storage, dataset, [group, target])
        alone = classes_in_one_group(values[target], values[group])
        share = float(values[target].isin(alone).mean()) if alone else 0.0
        if alone and "group_column" not in args and "cv_group_column" in overrides:
            # a proposed config runs as it is accepted: the group column it would set is
            # offered instead, with what it takes
            del overrides["cv_group_column"]
            set_codes = (
                "group_column_for_test",
                "group_column_not_in_test",
                "group_column_new_values",
                "group_column_dates_for_test",
            )
            warnings[:] = [w for w in warnings if w["code"] not in set_codes]
        if share > GROUP_CLASS_SHARE:  # removing them would remove most of the table
            column = clean_text(group)
            warnings.append(
                _warning(
                    "group_column_splits_classes",
                    f"most rows are of classes that each occur under one value of '{column}' "
                    f"only, so with group_column '{column}' training refuses to run; validate "
                    "without that group column",
                    group=column,
                )
            )
        elif alone:
            column, name = clean_text(group), clean_text(target)
            named = [clean_text(label) for label in alone[:_SINGLE_ROW_NAMED]]
            condition = " & ".join(f"{name} != {_condition_value(label)}" for label in named)
            warnings.append(
                _warning(
                    "group_one_value_class",
                    f"with group_column '{column}', training refuses to run because of these "
                    f"classes: each occurs under one value of '{column}' only ({', '.join(named)}; "
                    f"{len(alone)} in all), so a fold has none of it to learn from. Without "
                    "group_column the validation looks better than it will on rows of other "
                    f"values of '{column}'; for an honest one, remove those rows with the Slice "
                    f"rows module and a condition such as '{condition}', then set group_column "
                    f"to '{column}'",
                    group=column,
                    n=len(alone),
                    classes=", ".join(named),
                    condition=condition,
                )
            )
    if time_arg is not None:
        overrides["time_column"] = time_arg
    if time_index is not None:
        overrides["time_column"] = time_index.name
        column = clean_text(time_index.name)
        warnings.append(
            _warning(
                "time_index",
                f"column '{column}' holds a different whole number on every row and is named "
                "like a time, so it is proposed as time_column: the rows are validated in its "
                "order, later rows after earlier ones. If it is not a time, leave time_column "
                "empty and leave the column out",
                column=column,
            )
        )
    panel_date = None
    repeated = None
    if time_index is None and time_arg is None:
        repeated = repeated_time_column(ctx, dataset, profile, target)
    if repeated:
        column = clean_text(repeated[0])
        values, rows = f"{repeated[1]:,}", f"{dataset.n_rows / repeated[1]:.0f}"
        warnings.append(
            _warning(
                "time_index_repeated",
                f"column '{column}' is named like a time and runs through "
                f"{values} consecutive whole numbers, each on about "
                f"{rows} rows, so it may be the day or period "
                "of each row. If the rows are ordered in time and you will predict later times, "
                "time_column set to it validates later rows after earlier ones, so the score is "
                "not too good",
                column=column,
                values=values,
                rows=rows,
            )
        )
    elif (
        time_index is None
        and time_arg is None
        and "group_column" not in args  # the groups would have to end at several different times
        and (date := date_time_column(ctx, dataset, profile, target))
        and _order_works(found, date[1])
    ):
        panel_date = date
        column = clean_text(date[0])
        raw = ingest.read_dataset(ctx.storage, dataset, [date[0]])[date[0]]
        first = None if pd.api.types.is_datetime64_any_dtype(raw) else is_day_first(raw)
        if test_dates_later(ctx.storage, ctx.conn, dataset, date[0], date[1].max(), first, rows):
            overrides["time_column"] = date[0]
            warnings.append(
                _warning(
                    "time_test_later",
                    f"the dates in column '{column}' of the test data are all later than those of "
                    "the training rows, so the rows to predict follow the ones the model learns "
                    "from: it is proposed as time_column, which validates later rows after "
                    "earlier ones, so the score is not too good. Leave time_column empty to "
                    "validate on shuffled rows",
                    column=column,
                )
            )
        elif overrides.get("cv_group_column") != date[0]:  # else said as the group's warning
            warnings.append(
                _warning(
                    "time_hint",
                    f"column '{column}' holds dates, so it may order the rows in time. If you will "
                    "predict later dates, time_column set to it validates later rows after earlier "
                    "ones, so the score is not too good",
                    column=column,
                )
            )
    if (
        panel_date is not None
        and overrides.get("cv_group_column") != panel_date[0]  # whole dates are held out
        and time_index is None
        and time_arg is None
        and not repeated
        and "group_column" not in args  # the groups would have to end at several different times
        and (series := panel_series(ctx, dataset, profile, target, panel_date))
    ):
        keys, column = [clean_text(name) for name in series[0]], clean_text(series[1])
        names = ", ".join(f"'{name}'" for name in keys)
        warnings.append(
            _warning(
                "series_key",
                f"the rows look like a panel of series: there is one row for each date of "
                f"'{column}' in each combination of {names}. If you will predict later dates of "
                "these series, lags and rolling statistics per series (the lag and rolling "
                "modules, with lags at least as long as the horizon) usually help most, and "
                "time_column validates later rows after earlier ones",
                keys=", ".join(keys),
                column=column,
            )
        )
    # dates are left to the time checks, and a group column of other values in the test data to
    # its own warning
    elsewhere = {time_arg, time_index.name if time_index else None, overrides.get("time_column")}
    if any(
        w["code"]
        in ("group_column_for_test", "group_column_new_values", "group_column_dates_for_test")
        for w in warnings
    ):
        elsewhere.add(overrides["cv_group_column"])
    kept = [n for n in features if n not in set(ignored) and n not in elsewhere]
    new_groups = any(
        w["code"] in ("group_column_for_test", "group_column_new_values") for w in warnings
    )
    group = overrides.get("cv_group_column") if new_groups else None
    shift = shift_from_training(ctx.storage, ctx.conn, dataset, profile, kept, group)
    if (  # shuffled folds would not show how a log does on rows that differ from the training rows
        overrides.get("target_transform") == "auto"
        and "time_column" not in overrides
        and shift is not None
        and shift[0] >= SHIFT_AUC
    ):
        overrides["target_transform"] = "none"
        warnings = [w for w in warnings if w["code"] != "target_transform_auto"]
    if warning := _shift_warning(shift):
        warnings.append(warning)
        # unless a time column is set or offered already
        if "time_column" not in overrides and not repeated and panel_date is None:
            for name in shift[1]:
                values = larger_numbers_in_test(ctx.storage, ctx.conn, dataset, name, rows)
                group = overrides.get("cv_group_column")
                if values is not None and (
                    _order_works(found, values)
                    if group is None
                    else _group_order_works(ctx, dataset, found, values, group)
                ):
                    column = clean_text(name)
                    warnings.append(
                        _warning(
                            "time_test_larger",
                            f"the values of column '{column}' in the test data are all larger "
                            "than those of the training rows. If it counts time (the hour or the "
                            "step of each row, say), the rows to predict follow the ones the "
                            "model learns from: time_column set to it validates later rows after "
                            "earlier ones, so the score is not too good. If it does not count "
                            "time, leave time_column empty",
                            column=column,
                        )
                    )
                    break
    if "sort_metric" in overrides:
        overrides["sort_metric"] = _metric_for(
            overrides["sort_metric"], found.y, task, survival=event is not None
        )
    # the kappa of the most probable class is far below that of cut points fitted to the order
    # of the classes; the order of numbers is plain, that of text labels need not be alphabetical
    if (
        "decision" not in args
        and task == "classification"
        and overrides["sort_metric"] == "qwk"
        and pd.api.types.is_numeric_dtype(found.y)
        and found.y.nunique() > 2
    ):
        overrides["decision"] = "tuned"
    # a threshold of 0.5 is seldom the best one for F1 or MCC, least of all with a rare class.
    # F1 scores the class listed last: were that the common one, its best threshold would all but
    # stop predicting the other
    if (
        "decision" not in args
        and task == "classification"
        and overrides["sort_metric"] in THRESHOLD_METRICS
        and found.y.nunique() == 2
        and (overrides["sort_metric"] == "mcc" or _last_class_share(found.y) <= 0.5)
    ):
        overrides["decision"] = "tuned"
        warnings[:] = [w for w in warnings if w["code"] != "rare_class"]  # said by the decision
    # the class with the largest probability is not the best answer to a score that counts every
    # class alike: the best one has the largest probability relative to its share of the rows
    if (
        "decision" not in args
        and task == "classification"
        and overrides["sort_metric"] in BALANCED_METRICS
        and found.y.nunique() > 2
    ):
        overrides["decision"] = "balanced"
        warnings[:] = [w for w in warnings if w["code"] != "rare_class"]  # said by the decision
    if overrides.get("decision") == "tuned" and task == "classification":
        try:
            name = metrics.resolve(overrides["sort_metric"], task, "sort_metric")
            metrics.check_tuned(name, int(found.y.nunique()))
        except ConfigError as e:
            raise ToolError(clean_text(e, _MESSAGE_CHARS)) from None
    if overrides.get("decision") == "cost" and task == "classification":
        try:
            metrics.check_cost(int(found.y.nunique()))
        except ConfigError as e:
            raise ToolError(clean_text(e, _MESSAGE_CHARS)) from None
    if overrides.get("decision", "argmax") != "argmax" and task != "classification":
        raise ToolError("decision applies to a classification target only")
    if overrides.get("target_transform", "none") != "none":
        if task != "regression":
            raise ToolError("target_transform applies to a regression target only")
        if pd.api.types.is_numeric_dtype(found.y) and found.y.min() <= -1:
            raise ToolError("target_transform 'log1p' needs target values above -1")
    classes = class_count(found.y, task)
    if base is not None:
        # an id is only a guess from the values (whole numbers, each once), which naming it
        # overrules; every other reason to leave a column out means predictions could not use it
        why = [s for s in suggestions if s["column"] == clean_text(base) and s["code"] != "id"]
        reason = unusable.get(base) or (why[0]["reason"] if why else None)
        if reason or base in left_out:
            reason = reason or "constant column"
            raise ToolError(f"base_column cannot be used, as the column is left out: {reason}")
        ignored = [n for n in ignored if n != base]
        suggestions = [s for s in suggestions if s["column"] != clean_text(base)]
    try:
        config = TrainConfig(
            target=target,
            task=task if base is None else "regression",
            **{"max_runtime_secs": _runtime_secs(dataset, profile, classes), **overrides},
            ignored_columns=ignored,
        ).validate()
    except ConfigError as e:
        raise ToolError(clean_text(e, _MESSAGE_CHARS)) from None
    if config.decision == "cost":
        positive, miss, alarm = (
            _sorted_labels(found.y.dropna())[1],
            config.cost_miss,
            config.cost_false_alarm,
        )
        name = clean_text(positive)
        warnings.append(
            _warning(
                "cost_class",
                f"decision 'cost': a miss is a row of the class '{name}' (the one listed last) "
                f"given the other class, and costs {miss:g}; a false alarm is a row of the "
                f"other class given '{name}', and costs {alarm:g}",
                cls=name,
                miss=f"{miss:g}",
                alarm=f"{alarm:g}",
            )
        )
    need = runtime_need_secs(dataset, profile, classes)
    if "max_runtime_secs" not in args and need > config.max_runtime_secs * RUNTIME_SHORT_FACTOR:
        need_minutes, limit_minutes = math.ceil(need / 60), config.max_runtime_secs // 60
        warnings.append(
            _warning(
                "runtime_short",
                f"the data needs about {need_minutes} minutes to try enough models, but the "
                f"proposed max_runtime_secs is {limit_minutes} minutes: models may be cut by "
                "time and each kind tried with few settings. A larger max_runtime_secs is "
                "allowed; so is training on a part of the rows",
                need=f"{need_minutes:,}",
                limit=limit_minutes,
            )
        )
    # the columns training prepares: all but the target and the ones the proposal leaves out
    wide = max(0, dataset.n_cols - 1 - len(config.ignored_columns))
    floor = prep_floor_secs(wide)
    if config.max_runtime_secs < WIDE_PREP_FACTOR * floor:
        warnings.append(
            _warning(
                "wide_prep",
                f"the table has {dataset.n_cols - 1:,} columns and preparing them takes about "
                f"{math.ceil(floor):,} seconds (it varies with the load of the machine), so a "
                f"max_runtime_secs of {config.max_runtime_secs:,} may end with no model. A larger "
                "max_runtime_secs, or ignored_columns for the columns not needed, avoids that",
                columns=f"{dataset.n_cols - 1:,}",
                prep=f"{math.ceil(floor):,}",
                limit=f"{config.max_runtime_secs:,}",
            )
        )
    if wide >= WIDE_MIN_COLUMNS and wide >= WIDE_RATIO * dataset.n_rows:
        warnings.append(
            _warning(
                "many_more_columns_than_rows",
                f"the table has {wide:,} input columns and only {dataset.n_rows:,} rows; with so "
                "many more columns than rows the models may fit chance patterns, so the "
                "validation score may look better than the model does on new rows. Fewer "
                "columns (ignored_columns), or more rows, may help",
                columns=f"{wide:,}",
                rows=f"{dataset.n_rows:,}",
            )
        )
    if not ctx.allow_samples:
        warnings = [_without_labels(w) for w in warnings]
    notes = args.get("notes")
    return {
        "proposal": True,
        "config": config.to_dict(),
        "ignored_suggestions": suggestions,
        "warnings": warnings,
        "rationale": None if notes is None else clean_text(notes, _RATIONALE_CHARS),
    }


# --- links between the datasets of a project -------------------------------

_LINK_DATASETS = 8
_FLOAT_TYPES = ("halffloat", "float", "double")  # Arrow's names, as the schema keeps them
_LINK_FULL_ROWS = 5_000_000  # a key column of up to this many rows is read whole, else sampled
_LINK_SAMPLE_ROWS = 200_000
_LINK_SECS = 30.0  # the reading stops after this long, and the result says so
_MIN_SHARED = 0.5
_MIN_VALUE_KEYS = 100  # a key found by its values alone needs this many values: small ids overlap
_MIN_SEQUENCE_COVERAGE = 0.3  # of a key that is a run of whole numbers, found by values alone
_MIN_COVERAGE = 0.05  # of the longer key column, for names that are not the same
_MIN_REPEATED_KEYS = 20  # keys that repeat on both sides need this many values to be reported
# A whole-number column not named like an id (a count, a rank, an age) overlaps with a long id
# column by chance, so it is a key by its values alone only when they say so plainly: a key of
# many values that is not a run of whole numbers, holding nearly all values of the other column,
# the two sharing at least half the values of the longer one. Over the local tables, such links
# shared 90% and more of the longer column; a count inside a long id column 5%, a row index of a
# few hundred values inside counters up to 95%.
_MIN_NUMBER_KEYS = 1_000
_MIN_NUMBER_SHARED = 0.9
_MIN_NUMBER_COVERAGE = 0.5
_MAX_LINKS = 20
_LINK_VALUE_COLUMNS = 8  # columns of a dataset compared by their values, whatever their names
# the names that relate two columns say more than their values alone; the sort puts the most
# certain links first, and the next call is made on the first
_BASIS_RANK = {
    link_names.SAME_NAME: 0,
    link_names.TABLE_ID: 0,
    link_names.SIMILAR_NAME: 1,
    link_names.VALUES: 2,
    link_names.MEANING: 2,
}
_MAX_REPEATING_LINKS = 2  # links where both sides repeat come last and are the least certain
# Two datasets that no single column links (one row per value on a side) may be linked by two
# columns of the same name together, such as a person and an artist with one row per pair on one
# side: the columns each repeat on both sides, and together have one row each on one side. Of
# the local tables, such links shared 98% of the other side's pairs; tables of the same rows
# (one row per pair on both sides) and fact tables of stores and days (0% shared) were not links.
# One row per pair on both sides is a link when the datasets have no other column name in
# common (a yearly table and a longer reference table): of the local tables, every pair of files
# with the same rows that shared most pairs also shared 4 or more other column names.
_KEY_PAIR_COLUMNS = 8  # same-named columns of two datasets whose pairs are compared
_ASKED_COLUMNS = 60  # columns of a dataset named to the model, those with an id-like name first
_ASKED_LINKS = 10  # links of the model's answer that are looked at
_REPORT_LINKS = {
    "type": "function",
    "function": {
        "name": "report_links",
        "description": "Report the pairs of columns that identify the same thing.",
        "parameters": {
            "type": "object",
            "properties": {
                "links": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "table_a": {"type": "string"},
                            "column_a": {"type": "string"},
                            "table_b": {"type": "string"},
                            "column_b": {"type": "string"},
                        },
                        "required": ["table_a", "column_a", "table_b", "column_b"],
                    },
                }
            },
            "required": ["links"],
        },
    },
}


def _key_set(frame: pd.DataFrame, column: str) -> tuple[set[str], bool] | None:
    """The distinct values of the column as text and whether each appears once, or None if the
    column cannot be a key: constant, or a float that is not a whole number (a whole-number
    column with gaps is read as float)."""
    s = frame[column].dropna()
    if pd.api.types.is_float_dtype(s.dtype):
        if not (s == s.round()).all():
            return None
        s = s.astype("int64")
    distinct = s.drop_duplicates()
    if len(distinct) < 2:
        return None
    return set(distinct.astype(str)), len(distinct) == len(s)


def _key_tuples(frame: pd.DataFrame, columns: list[str]) -> tuple[set[str], bool] | None:
    """What ``_key_set`` gives for several columns that identify a row together: the distinct
    combinations as text and whether each appears once. A row with a missing part is left out."""
    whole = frame[columns].dropna()
    parts = []
    for column in columns:
        s = whole[column]
        if pd.api.types.is_float_dtype(s.dtype):
            if not (s == s.round()).all():
                return None
            s = s.astype("int64")
        parts.append(s.astype(str))
    combined = parts[0].str.cat(parts[1:], sep="\x1f")
    distinct = combined.drop_duplicates()
    if len(distinct) < 2:
        return None
    return set(distinct), len(distinct) == len(combined)


def _read_keys(ctx: ToolContext, dataset: Dataset, columns: list[str]) -> tuple[pd.DataFrame, bool]:
    """The columns of the dataset, whole when it is small enough, else a sample spread over
    the file; and whether it is a sample."""
    if dataset.n_rows <= _LINK_FULL_ROWS:
        return ingest.read_dataset(ctx.storage, dataset, columns), False
    return ingest.read_dataset_spread(ctx.storage, dataset, _LINK_SAMPLE_ROWS, columns), True


def _value_columns(dataset: Dataset, usable: dict[str, str]) -> list[str]:
    """The columns of the dataset compared by their values alone: those with an id-like name
    first, at most ``_LINK_VALUE_COLUMNS``."""
    names = list(usable.values())
    names.sort(key=lambda n: not link_names.is_id_like(n))  # stable: the file's order within
    return names[:_LINK_VALUE_COLUMNS]


def _is_sequence(values: set[str]) -> bool:
    """The values are whole numbers with none missing between the smallest and the largest: a
    row number, or a list of ids that other ids can overlap by chance."""
    try:
        numbers = [int(v) for v in values]
    except ValueError:
        return False
    return max(numbers) - min(numbers) + 1 == len(numbers)


def _link(
    a: Dataset, b: Dataset, column_a: str, column_b: str, basis: str, found, key_ok=(True, True)
) -> dict | None:
    """The link of the two columns given their key sets, or None when the values do not say
    they are one key."""
    (values_a, unique_a), (values_b, unique_b) = found
    if basis != link_names.SAME_NAME and (
        len(values_a & values_b) / max(len(values_a), len(values_b)) < _MIN_COVERAGE
    ):
        # a few small ids inside a long id column overlap by chance; but many keys that no run of
        # numbers explains, in a column that names the id of that very table, are the rows of
        # that table that this one uses (3,000 customers of a table of 250,000)
        inter = values_a & values_b
        if not (
            basis == link_names.TABLE_ID
            and len(inter) >= _MIN_VALUE_KEYS
            and not _is_sequence(inter)
        ):
            return None
    if basis == link_names.VALUES:
        # one side is the key and most values of the other are in it
        if unique_a == unique_b:
            return None
        key, other = (values_a, values_b) if unique_a else (values_b, values_a)
        inter = len(key & other)
        if inter < _MIN_VALUE_KEYS or inter / len(other) < _MIN_SHARED:
            return None
        if inter / len(key) < _MIN_SEQUENCE_COVERAGE and _is_sequence(key):
            return None  # a row number or a short list of ids that the other column only touches
        if not all(key_ok) and not (
            len(key) >= _MIN_NUMBER_KEYS
            and not _is_sequence(key)
            and inter / len(other) >= _MIN_NUMBER_SHARED
            and inter / max(len(key), len(other)) >= _MIN_NUMBER_COVERAGE
        ):
            return None  # a whole-number column not named like an id: see _MIN_NUMBER_KEYS
        shared = inter / len(other)
    elif basis == link_names.MEANING:
        # the model named the columns: one side still has to be the key, and most values of the
        # other are in it, but a short key or a small integer is no reason to refuse
        if not (unique_a or unique_b):
            return None
        if unique_a and unique_b:
            if _is_sequence(values_a) and _is_sequence(values_b):
                return None  # two row numbers
            key, other = sorted((values_a, values_b), key=len, reverse=True)
        else:
            key, other = (values_a, values_b) if unique_a else (values_b, values_a)
        inter = len(key & other)
        if inter < _MIN_REPEATED_KEYS or inter / len(other) < _MIN_SHARED:
            return None
        shared = inter / len(other)
    else:
        # the share of the smaller set of values that the larger one has
        shared = len(values_a & values_b) / min(len(values_a), len(values_b))
        if shared < _MIN_SHARED:
            return None
        if not (unique_a or unique_b) and min(len(values_a), len(values_b)) < _MIN_REPEATED_KEYS:
            return None  # few values on both sides: a category such as a label, not a key
    link = {"datasets": [a.id, b.id]}
    if column_a == column_b:
        link["column"] = clean_text(column_a)
    else:
        link["columns"] = [clean_text(column_a), clean_text(column_b)]
    link["relation"] = (
        "one_to_one"
        if unique_a and unique_b
        else "one_to_many"
        if unique_a or unique_b
        else "many_to_many"
    )
    link["one_row_per_key"] = a.id if unique_a else b.id if unique_b else None
    link["shared"] = round(shared, 2)
    if basis != link_names.SAME_NAME:  # the usual case is not said
        link["basis"] = basis
    return link


def _key_pairs(
    d: Dataset, datasets: list[Dataset], usable: dict[int, dict[str, str]], keys: dict
) -> set[tuple[str, str]]:
    """The pairs of columns of ``d`` to compare as one key with another dataset: two columns
    whose names another dataset has too, each repeating in ``d`` (a column with one row per
    value is a key alone), no name with a comma (the key is written comma-separated)."""
    pairs = set()
    for other in datasets:
        if other.id == d.id:
            continue
        shared = sorted(usable[d.id].keys() & usable[other.id].keys())[:_KEY_PAIR_COLUMNS]
        names = [
            usable[d.id][k]
            for k in shared
            if "," not in usable[d.id][k]
            and (found := keys.get((d.id, usable[d.id][k]))) is not None
            and not found[1]
        ]
        pairs.update(itertools.combinations(names, 2))
    return pairs


def _other_names_shared(a: Dataset, b: Dataset, pair: tuple[str, str]) -> bool:
    """Whether the two datasets have a column name in common (case aside) besides the pair."""
    names_a = {clean_text(n).lower() for n, _ in a.schema}
    names_b = {clean_text(n).lower() for n, _ in b.schema}
    return bool((names_a & names_b) - {clean_text(n).lower() for n in pair})


def _pair_links(
    datasets: list[Dataset], usable: dict[int, dict[str, str]], links: list, pair_keys: dict
) -> list:
    """The links by two columns together of the datasets that no single column links with one
    row per value on a side: the pair with one row each on one side, most of the other side's
    pairs among them, and at least 5% of the longer side shared. With one row each on both sides,
    most pairs of the shorter side among the longer's, when the two datasets have no other
    column name in common: a yearly table and a long reference table by country and year (one to
    one, the reference the side to join), not the same rows in two files, which repeat other
    columns. One link per two datasets, the most shared."""
    linked = {
        frozenset(link["datasets"]) for _, link in links if link["relation"] != "many_to_many"
    }
    found = []
    for i, a in enumerate(datasets):
        for b in datasets[i + 1 :]:
            if frozenset((a.id, b.id)) in linked:
                continue
            best = None
            for (owner, pair), values_a in pair_keys.items():
                if owner != a.id or values_a is None:
                    continue
                names_b = tuple(usable[b.id].get(clean_text(n).lower()) for n in pair)
                values_b = pair_keys.get((b.id, names_b))
                if values_b is None or not (values_a[1] or values_b[1]):
                    continue
                both = values_a[1] and values_b[1]
                if both and _other_names_shared(a, b, pair):
                    continue  # the same rows in two files
                if both:  # the longer side is the key, the one to join
                    (key, _), (other, _) = sorted((values_a, values_b), key=lambda v: -len(v[0]))
                else:
                    (key, _), (other, _) = sorted((values_a, values_b), key=lambda v: not v[1])
                inter = len(key & other)
                shared = inter / len(other)
                if (
                    inter >= _MIN_VALUE_KEYS
                    and shared >= _MIN_SHARED
                    and (both or inter / max(len(key), len(other)) >= _MIN_COVERAGE)
                    and (best is None or shared > best[0])
                ):
                    one = a.id if key is values_a[0] else b.id
                    best = (shared, pair, len(key | other), one, both)
            if best is not None:
                shared, pair, size, one, both = best
                link = {
                    "datasets": [a.id, b.id],
                    "keys": [clean_text(n) for n in pair],
                    "relation": "one_to_one" if both else "one_to_many",
                    "one_row_per_key": one,
                    "shared": round(shared, 2),
                }
                found.append((size, link))
    return found


def _asked_links(
    ask: Callable[[str, dict], dict | None],
    datasets: list[Dataset],
    usable: dict[int, dict[str, str]],
    unlinked: set[int],
) -> list[tuple[Dataset, Dataset, str, str]]:
    """The pairs of columns the model takes to identify the same thing, for the datasets that
    no link reaches. It sees only names; the columns of an unlinked dataset whose name another
    dataset has are left out, as the names compared them already. Of its answer, the pairs
    that name two datasets and a column of each, in the order of ``datasets``; their values
    decide afterwards."""
    # a test or predict dataset holds the columns of a train one: it is neither asked about nor
    # offered, so the names of a train dataset are compared with the other train datasets
    train = [d for d in datasets if d.type == DatasetType.TRAIN]
    if len(train) < 2:
        return []
    by_name: dict[str, list[Dataset]] = {}
    for d in train:
        by_name.setdefault(clean_text(d.name).lower(), []).append(d)
    lines = []
    offered: dict[int, set[str]] = {}  # the names (lower case) of each dataset the model saw
    for d in train:
        columns = usable[d.id]
        if d.id in unlinked:
            elsewhere = {k for o in train if o.id != d.id for k in usable[o.id]}
            columns = {k: n for k, n in columns.items() if k not in elsewhere}
        names = sorted(columns.values(), key=lambda n: not link_names.is_id_like(n))[
            :_ASKED_COLUMNS
        ]
        offered[d.id] = {clean_text(n).lower() for n in names}
        lines.append(f"{clean_text(d.name)}: " + ", ".join(map(clean_text, names)))
    if not any(
        usable[d.id].keys() - {k for o in train if o.id != d.id for k in usable[o.id]}
        for d in train
        if d.id in unlinked
    ):
        return []  # every name of the unlinked datasets is in another: nothing to ask
    unlinked_names = [clean_text(d.name) for d in train if d.id in unlinked]
    question = (
        "Tables and their columns (for "
        + ", ".join(unlinked_names)
        + " only the columns whose name occurs in no other table):\n"
        + "\n".join(lines)
        + f"\n\nThe tables {', '.join(unlinked_names)} are not linked to the others yet. For"
        " each of them, find the column that identifies the same thing (a person, an item, a"
        " place, a date) as a column of another table, so that the two tables can be joined on"
        " them. The columns have different names. Amounts, counts, flags and categories are not"
        " keys. Give at most one pair for each of these tables, and none if there is no such"
        " column. Report them with report_links."
    )
    answer = ask(question, _REPORT_LINKS)
    items = answer.get("links") if isinstance(answer, dict) else None
    asked: list[tuple[Dataset, Dataset, str, str]] = []
    for item in items[:_ASKED_LINKS] if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        fields = [item.get(k) for k in ("table_a", "column_a", "table_b", "column_b")]
        if not all(isinstance(f, str) for f in fields):
            continue
        table_a, column_a, table_b, column_b = fields
        found_a = by_name.get(table_a.strip().lower(), [])
        found_b = by_name.get(table_b.strip().lower(), [])
        if len(found_a) != 1 or len(found_b) != 1 or found_a[0].id == found_b[0].id:
            continue
        a, b = found_a[0], found_b[0]
        if not {a.id, b.id} & unlinked:
            continue
        key_a, key_b = clean_text(column_a).lower(), clean_text(column_b).lower()
        if key_a not in offered[a.id] or key_b not in offered[b.id]:
            continue  # a column the model was not shown
        name_a, name_b = usable[a.id][key_a], usable[b.id][key_b]
        if datasets.index(a) > datasets.index(b):
            a, b, name_a, name_b = b, a, name_b, name_a
        if (a, b, name_a, name_b) not in asked:
            asked.append((a, b, name_a, name_b))
    return asked


def _project_links(
    ctx: ToolContext,
    project_id: str,
    skip: set[int] = frozenset(),
    first: set[int] = frozenset(),
    last: set[int] = frozenset(),
) -> tuple[list[dict], list[Dataset], list[Dataset], bool, bool]:
    """The links to show for a project, ranked, with the datasets examined and all of them, and
    whether any was sampled and whether the time ran out. The datasets in ``skip`` are not
    examined and take no place among the ``_LINK_DATASETS`` read; those in ``first`` are read
    before the others, the newest first, and those in ``last`` after them."""
    every = projects.list_datasets(ctx.conn, project_id)
    kept = [d for d in every if d.id not in skip]
    datasets = sorted(
        kept, key=lambda d: (d.id not in first, d.id in last, -d.id if d.id in first else d.id)
    )
    datasets = datasets[:_LINK_DATASETS]
    # a column stored as a float cannot be a key (the file's types are in the schema)
    usable = {
        d.id: {clean_text(n).lower(): n for n, kind in d.schema if kind not in _FLOAT_TYPES}
        for d in datasets
    }
    wanted: dict[int, set[str]] = {d.id: set() for d in datasets}
    id_like = {
        d.id: [n for n in usable[d.id].values() if link_names.is_id_like(n)] for d in datasets
    }
    # a whole-number column whose name does not say id is held to the stricter rule of
    # _MIN_NUMBER_KEYS: a small integer such as a count or a rank overlaps with any other
    key_columns = {
        d.id: {
            n
            for n, kind in d.schema
            if kind not in _FLOAT_TYPES
            and (link_names.is_id_like(n) or not kind.startswith(("int", "uint")))
        }
        for d in datasets
    }
    pairs = []  # (dataset, dataset, column, column, basis): pairs whose names say they may match
    for i, a in enumerate(datasets):
        for b in datasets[i + 1 :]:
            matched = [
                (usable[a.id][k], usable[b.id][k])
                for k in usable[a.id].keys() & usable[b.id].keys()
            ]
            matched += [
                (x, y) for x in id_like[a.id] for y in id_like[b.id] if x.lower() != y.lower()
            ]
            for column_a, column_b in matched:
                basis = link_names.related(a.name, column_a, b.name, column_b)
                if basis is not None:
                    pairs.append((a, b, column_a, column_b, basis))
                    wanted[a.id].add(column_a)
                    wanted[b.id].add(column_b)
    for d in datasets:
        wanted[d.id].update(_value_columns(d, usable[d.id]))
    keys: dict[tuple[int, str], tuple[set[str], bool] | None] = {}
    pair_keys: dict[tuple[int, tuple[str, str]], tuple[set[str], bool] | None] = {}
    sampled = cut = False
    started = time.monotonic()
    for d in datasets:
        if not wanted[d.id]:
            continue
        if time.monotonic() - started > _LINK_SECS:
            cut = True
            break
        frame, was_sample = _read_keys(ctx, d, sorted(wanted[d.id]))
        sampled = sampled or was_sample
        for column in wanted[d.id]:
            keys[d.id, column] = _key_set(frame, column)
        for pair in _key_pairs(d, datasets, usable, keys):
            pair_keys[d.id, pair] = _key_tuples(frame, list(pair))
        del frame
    links = []
    examined = set()  # the pairs the names said to compare: the values judged them already
    for a, b, column_a, column_b, basis in pairs:
        found = keys.get((a.id, column_a)), keys.get((b.id, column_b))
        if None in found:
            continue
        examined.add((a.id, column_a, b.id, column_b))
        link = _link(a, b, column_a, column_b, basis, found)
        if link is not None:
            links.append((len(found[0][0] | found[1][0]), link))
    for i, a in enumerate(datasets):
        for b in datasets[i + 1 :]:
            for column_a in _value_columns(a, usable[a.id]):
                for column_b in _value_columns(b, usable[b.id]):
                    found = keys.get((a.id, column_a)), keys.get((b.id, column_b))
                    if None in found or (a.id, column_a, b.id, column_b) in examined:
                        continue
                    key_ok = (column_a in key_columns[a.id], column_b in key_columns[b.id])
                    link = _link(a, b, column_a, column_b, link_names.VALUES, found, key_ok)
                    if link is not None:
                        links.append((len(found[0][0] | found[1][0]), link))
    links += _pair_links(datasets, usable, links, pair_keys)
    if ctx.ask_model is not None and not cut:
        # a dataset with no one-to-many link has none the names or the values show
        reached = {
            i for _, link in links if link["relation"] != "many_to_many" for i in link["datasets"]
        }
        # a test or predict dataset holds the columns of a train one: no link is expected
        unlinked = {d.id for d in datasets if d.type == DatasetType.TRAIN} - reached
        waiting = time.monotonic()
        asked = _asked_links(ctx.ask_model, datasets, usable, unlinked) if unlinked else []
        started += time.monotonic() - waiting  # the wait for the model is not the reading's
        linked = {
            (link["datasets"][0], *_base_columns(link, link["datasets"][0]), link["datasets"][1])
            for _, link in links
        }
        # the values judged these columns by the rules for names that say nothing, which the
        # model's reading of the names can set aside; a link found already is not repeated
        asked = [
            p for p in asked if (p[0].id, clean_text(p[2]), clean_text(p[3]), p[1].id) not in linked
        ]
        for d in datasets:
            missing = {n for a, b, na, nb in asked for x, n in ((a, na), (b, nb)) if x is d} - {
                column for (i, column) in keys if i == d.id
            }
            if not missing:
                continue
            if time.monotonic() - started > _LINK_SECS:
                cut = True
                break
            frame, was_sample = _read_keys(ctx, d, sorted(missing))
            sampled = sampled or was_sample
            for column in missing:
                keys[d.id, column] = _key_set(frame, column)
            del frame
        for a, b, column_a, column_b in asked:
            found = keys.get((a.id, column_a)), keys.get((b.id, column_b))
            if None not in found:
                link = _link(a, b, column_a, column_b, link_names.MEANING, found)
                if link is not None:
                    links.append((len(found[0][0] | found[1][0]), link))
    links.sort(
        key=lambda item: (
            item[1]["relation"] == "many_to_many",
            -item[0] if item[1]["relation"] == "many_to_many" else 0,
            _BASIS_RANK[item[1].get("basis", link_names.SAME_NAME)],
            -item[1]["shared"],
        )
    )
    links = [link for _, link in links]
    repeating = 0
    shown = []
    for link in links:
        repeating += link["relation"] == "many_to_many"
        if repeating <= _MAX_REPEATING_LINKS:
            shown.append(link)
    return shown[:_MAX_LINKS], datasets, every, sampled, cut


def _find_table_links(ctx: ToolContext, args: dict) -> dict:
    project_id = args["project_id"]
    _authorize(ctx, project_id)
    shown, datasets, every, sampled, cut = _project_links(ctx, project_id)
    result = {
        "links": shown,
        "sampled": sampled,
        "next_step": (_NEXT_TO_JOIN if shown else "") + _NEXT_TO_TRAIN,
    }
    if len(every) > len(datasets):
        result["n_datasets_not_examined"] = len(every) - len(datasets)
    if cut:
        result["truncated"] = True  # the time ran out before every dataset was read
    # the column names go first when the result is too large: the links name datasets by id
    listed = _LINK_COLUMNS
    while True:
        full = {"datasets": [_linked_dataset(d, listed) for d in datasets], **result}
        if listed == 0 or fits(full, ctx.max_result_bytes):
            return full
        listed //= 2


# --- propose_join ---------------------------------------------------------


def _join_columns_added(
    dataset: Dataset, keys: list[str], chosen: list[str], summarize: bool
) -> int:
    """How many columns Join adds: the chosen ones (all but the key if none are chosen), or with
    ``summarize`` a count, and four for each number or one for any other column."""
    kinds = {name: kind for name, kind in dataset.schema if name not in keys}
    if chosen:
        kinds = {name: kinds[name] for name in chosen if name in kinds}
    if not summarize:
        return len(kinds)
    numbers = sum(k.startswith(("int", "uint")) or k in _FLOAT_TYPES for k in kinds.values())
    return 1 + 4 * numbers + len(kinds) - numbers


def _key_args(names: list[str], args: dict, name: str, where: str) -> list[str]:
    """The key columns named by ``args[name]``: one column, or several (comma-separated) that
    identify a row together, as the schema's names."""
    text = args.get(name) or ""
    if text in names:  # one column, whose name may have a comma
        given = [text]
    else:
        given = [c.strip() for c in text.split(",") if c.strip()]
    resolved = [_resolve_column(names, g, where) for g in given]
    if len(set(resolved)) != len(resolved):
        raise ToolError(f"{name} names a column twice")
    return resolved


def _propose_join(ctx: ToolContext, args: dict) -> dict:
    base = _dataset(ctx, args["dataset_id"])
    other = _dataset(ctx, args["other_dataset_id"])
    if base.project_id != other.project_id:
        raise ToolError("the two datasets are in different projects")
    if base.id == other.id:
        raise ToolError("a dataset cannot be joined to itself")
    base_names = [name for name, _ in base.schema]
    other_names = [name for name, _ in other.schema]
    keys = _key_args(base_names, args, "key", "base dataset")
    if not keys:
        raise ToolError("name the key column (key)")
    other_keys = _key_args(other_names, args, "other_key", "other dataset") or [
        _resolve_column(other_names, k, "other dataset") for k in keys
    ]
    if len(keys) != len(other_keys):
        raise ToolError("the key and the other key must name the same number of columns")
    given = args.get("columns", "")
    names = [given] if given in other_names else [c.strip() for c in given.split(",") if c.strip()]
    chosen = [_resolve_column(other_names, c, "other dataset") for c in names]
    chosen = [c for c in dict.fromkeys(chosen) if c not in other_keys]
    if not all(_is_plain(name) for name in (*keys, *other_keys, *chosen)):
        raise ToolError("a column name is not plain text and cannot be proposed")
    summarize = bool(args.get("summarize", False))
    cutoff = {}  # only the other dataset's rows from before each row's time
    if args.get("time") or args.get("other_time") or args.get("span"):
        if not (args.get("time") and args.get("other_time")):
            raise ToolError(
                "a cutoff by time needs time (a column of the base dataset) and other_time (a "
                "column of the other dataset)"
            )
        if not summarize:
            raise ToolError("a cutoff by time needs summarize")
        cutoff = {
            "time": _resolve_column(base_names, args["time"], "base dataset"),
            "other_time": _resolve_column(other_names, args["other_time"], "other dataset"),
            "span": args.get("span") or 0,
        }
        if not (_is_plain(cutoff["time"]) and _is_plain(cutoff["other_time"])):
            raise ToolError("a column name is not plain text and cannot be proposed")
        chosen = [c for c in chosen if c != cutoff["other_time"]]
    shown = ", ".join(f"'{clean_text(k)}'" for k in other_keys)

    warnings: list[dict] = []
    try:
        base_frame, base_sampled = _read_keys(ctx, base, keys)
        other_frame, other_sampled = _read_keys(ctx, other, other_keys)
        if len(keys) == 1:
            base_set = _key_set(base_frame, keys[0])
            other_set = _key_set(other_frame, other_keys[0])
        else:
            base_set = _key_tuples(base_frame, keys)
            other_set = _key_tuples(other_frame, other_keys)
    except (KeyError, ValueError):  # a column the file cannot give: the checks are skipped
        base_set = other_set = None
        base_sampled = other_sampled = False
    if other_set is not None and not other_set[1] and not summarize:
        warnings.append(
            _warning(
                "join_key_repeats",
                f"the values of {shown} repeat in the other dataset, so the "
                "join is refused unless summarize is on",
                column=", ".join(clean_text(k) for k in other_keys),
            )
        )
    # the share of matching keys is judged on whole columns only: two samples of a large pair
    # of datasets share far fewer keys than the datasets do
    if base_set is not None and other_set is not None and not (base_sampled or other_sampled):
        matched = len(base_set[0] & other_set[0]) / len(base_set[0])
        if matched < _MIN_SHARED:
            warnings.append(
                _warning(
                    "join_few_matches",
                    f"only {matched:.0%} of the key values of the base dataset are in the "
                    "other dataset, so most rows would get empty values",
                    share=f"{matched * 100:.0f}",
                )
            )
    cells = base.n_rows * (
        len(base_names) + _join_columns_added(other, other_keys, chosen, summarize)
    )
    if cells > MAX_OUTPUT_CELLS:
        warnings.append(
            _warning(
                "join_too_large",
                f"the result would have about {cells // 10**6} million cells, over the limit of "
                f"{MAX_OUTPUT_CELLS // 10**6} million; name fewer columns",
                cells=str(cells // 10**6),
                limit=str(MAX_OUTPUT_CELLS // 10**6),
            )
        )
    if len(keys) == 1:
        key_config = {"key": keys[0], "other_key": "" if other_keys == keys else other_keys[0]}
    else:  # several columns identify a row together
        key_config = {
            "key": "",
            "keys": keys,
            "other_key": "",
            "other_keys": [] if other_keys == keys else other_keys,
        }
    config = {
        "other_dataset_id": other.id,
        **key_config,
        "summarize": summarize,
        "columns": chosen,
        **cutoff,
    }
    notes = args.get("notes")
    return {
        "proposal": True,
        "kind": "join",
        "config": config,
        "warnings": warnings,
        "rationale": None if notes is None else clean_text(notes, _RATIONALE_CHARS),
    }


# --- propose_first_join -----------------------------------------------------


def _sides(link: dict) -> tuple[int, int]:
    """The dataset with one row per key (the first dataset of a one-to-one link), then the other."""
    a, b = link["datasets"]
    return (b, a) if link["one_row_per_key"] == b else (a, b)


def _base_columns(link: dict, base: int) -> tuple[str, str]:
    """The key column of ``base`` in ``link``, and the key column of the other dataset; the
    columns of a key of two, comma-separated, as ``propose_join`` takes them."""
    if "keys" in link:
        return (", ".join(link["keys"]),) * 2
    column_base, column_other = link.get("columns") or [link["column"]] * 2
    if base == link["datasets"][0]:
        return column_base, column_other
    return column_other, column_base


def _joined_into(
    ctx: ToolContext, dataset_id: int, by_id: dict[int, Dataset] | None = None
) -> set[int]:
    """The datasets that Join jobs joined into the dataset: the base each started from and the
    dataset it added, and theirs in turn; through a dataset a module made fuller (``_source``,
    with ``by_id``), the dataset it was made from and what was joined into that."""
    joined: set[int] = set()
    waiting = [dataset_id]
    while waiting:
        current = waiting.pop()
        job = store.join_of(ctx.conn, current)
        if job is None:
            made = by_id.get(current) if by_id else None
            source = _source(ctx, made, by_id) if made is not None else None
            if source is not None and source.id not in joined and source.id != dataset_id:
                joined.add(source.id)
                waiting.append(source.id)
            continue
        for found in (job.payload["dataset_id"], job.payload["params"]["other_dataset_id"]):
            if found not in joined and found != dataset_id:
                joined.add(found)
                waiting.append(found)
    return joined


def _source(ctx: ToolContext, dataset: Dataset, by_id: dict[int, Dataset]) -> Dataset | None:
    """The dataset that module jobs made ``dataset`` from, through any made in between and since
    deleted, when ``dataset`` holds its rows and every one of its columns (a column added with
    Calc, lags, ...) and is of its type; else None."""
    found, seen = store.made_from(ctx.conn, dataset.id), set()
    while found is not None and found not in by_id and found not in seen:
        seen.add(found)
        found = store.made_from(ctx.conn, found)
    source = by_id.get(found)
    if (
        source is not None
        and source.type == dataset.type
        and source.n_rows == dataset.n_rows
        and {n for n, _ in source.schema} <= {n for n, _ in dataset.schema}
    ):
        return source
    return None


def _enriched(ctx: ToolContext, every: list[Dataset]) -> set[int]:
    """The datasets of ``every`` that a module job made a fuller one from (``_source``): a join
    takes that one in their place, so what the user added is not left behind."""
    by_id = {d.id: d for d in every}
    return {source.id for d in every if (source := _source(ctx, d, by_id)) is not None}


def _of_training_data(ctx: ToolContext, dataset: Dataset, by_id: dict[int, Dataset]) -> bool:
    """Whether the dataset is training data and so is what module jobs made it from, as far back
    as the datasets of ``by_id`` go: a Join of the test data is stored as training data too."""
    found, seen, source = dataset.id, set(), dataset
    while found is not None and found not in seen:
        seen.add(found)
        source = by_id.get(found, source)
        found = store.made_from(ctx.conn, found)
    return dataset.type == source.type == DatasetType.TRAIN


def _first_join(
    links: list[dict],
    holders: set[int],
    target: str,
    joined: dict[int, set[int]],
    training: set[int],
) -> tuple[dict, int] | None:
    """The best link of a dataset in ``holders`` (those with the column to predict) that a join
    can follow, and the base: the dataset of ``holders`` it links. The datasets in ``training``
    come first: a test file that has the column too (empty on the rows to predict, say) is not
    what the model learns from. A link where both sides repeat is left out, since one side would
    have to be summarized first, and so is a link on the column to predict itself, since the rows
    of the other dataset would follow from the answer (a table that describes each class), and a
    link to a dataset already joined into the base (``joined``)."""
    for group in (holders & training, holders - training):
        for link in links:
            base = next((d for d in link["datasets"] if d in group), None)
            if (
                base is not None
                and link["relation"] != "many_to_many"
                and _base_columns(link, base)[0].lower() != target
                and not set(link["datasets"]) & joined[base]
            ):
                return link, base
    return None


def _propose_first_join(ctx: ToolContext, args: dict) -> dict:
    project_id = args["project_id"]
    _authorize(ctx, project_id)
    if not args.get("target"):
        raise ToolError(
            "the first join depends on the column to predict: ask the user which column it is, "
            "then call again with target",
            code="no_target",
        )
    wanted = args["target"].lower()
    # A dataset a module made fuller (a column added with Calc) takes the place of the one it
    # was made from, unless no link a join can follow starts from it: then the search runs again
    # on the datasets as they are.
    listed = projects.list_datasets(ctx.conn, project_id)
    replaced = _enriched(ctx, listed)
    # The datasets joined into training data with the column to predict take no place among
    # those read (they are not joined again), and the training data with that column is read
    # first, the newest (the last join) first: a project of many datasets still reads the dataset
    # to go on from and the tables left to join. Its test and prediction data with the column
    # are then read last, so that many of them leave the training data and the tables a place
    # (with no training data that has the column, they are read first). A table joined only into
    # the test data is still read, as the training data has yet to get it; the test data itself
    # is not once it is joined.
    holding = {d.id for d in listed if any(n.lower() == wanted for n, _ in d.schema)}
    listed_by_id = {d.id: d for d in listed}
    training = {d.id for d in listed if d.id in holding and _of_training_data(ctx, d, listed_by_id)}
    done = {
        d
        for each in holding
        for d in _joined_into(ctx, each, listed_by_id)
        if each in training or d in holding
    }
    ahead = (holding & training) - done or holding - done
    for skip in (replaced | done, done) if replaced else (done,):
        links, datasets, every, *_ = _project_links(
            ctx, project_id, skip, ahead, holding - done - ahead
        )
        holders = {d.id for d in datasets if any(n.lower() == wanted for n, _ in d.schema)}
        # A dataset a join made takes the place of the datasets it was made from: the next join
        # starts from it and does not add them again. Every dataset with the column counts, so a
        # joined dataset past those the search reads still keeps its base from being joined
        # again.
        made = {d.id for d in every if any(n.lower() == wanted for n, _ in d.schema)}
        by_id = {d.id: d for d in every}
        joined = {d: _joined_into(ctx, d, by_id) for d in made}
        holders -= {d for each in made for d in joined[each]}
        chosen = _first_join(links, holders, wanted, joined, training) if holders else None
        if chosen is not None:
            break
    if not made:
        raise ToolError(
            f"no dataset of the project has a column named {args['target']!r}",
            code="no_target_column",
        )
    if chosen is None and any(store.join_of(ctx.conn, d) for d in made):
        raise ToolError(
            "the links that a join can follow from the datasets with that column are joined "
            "already; train on the joined dataset, or add another table with propose_join, "
            "naming its key",
            code="joined",
        )
    if chosen is None:
        raise ToolError(
            "no dataset with that column has a link that a join can follow; call "
            "find_table_links to see how the datasets relate",
            code="no_link",
        )
    link, base = chosen
    other = next(d for d in link["datasets"] if d != base)
    column_base, column_other = _base_columns(link, base)
    join = {
        "dataset_id": base,
        "other_dataset_id": other,
        "key": column_base,
        "other_key": column_other,
        # the other dataset has several rows per key: a row of the base gets their summary
        "summarize": link["one_row_per_key"] == base and link["relation"] == "one_to_many",
    }
    return {**_propose_join(ctx, join), "dataset_id": base}


# --- listings -------------------------------------------------------------


def _listing(key: str, items: list, limit: int) -> dict:
    """``{key: items}`` cut to ``limit``, saying so when it was."""
    result = {key: items[:limit]}
    if len(items) > limit:
        result["truncated"] = True
        result["truncated_lists"] = [key]
        result[f"n_more_{key}"] = len(items) - limit
    return result


def _access_label(ctx: ToolContext, project_id: str) -> str:
    """What the user may do in the project, as the rest of Fione decides it: only an admin
    reaches a project without owning or being a member of it, and a global viewer is held to
    ``viewer`` whatever the membership. A label only; no decision rests on it."""
    access = project_access(ctx.conn, ctx.user, project_id)
    if access is None:
        return Role.ADMIN.value
    return ProjectAccess.VIEWER.value if ctx.user.role == Role.VIEWER else access.value


def _list_projects(ctx: ToolContext, args: dict) -> dict:
    readable = [
        p
        for p in projects.list_projects(ctx.conn, ctx.user)
        if ctx.project_id is None or p.id == ctx.project_id
    ]
    result = _listing("projects", readable, _MAX_PROJECTS)
    result["projects"] = [
        {
            "id": p.id,
            "name": clean_text(p.name),
            "access": _access_label(ctx, p.id),
            "n_datasets": projects.count_datasets(ctx.conn, p.id),
            "n_models": projects.count_models(ctx.conn, p.id),
        }
        for p in result["projects"]
    ]
    return result


def _list_datasets(ctx: ToolContext, args: dict) -> dict:
    _authorize(ctx, args["project_id"])
    datasets = projects.list_datasets(ctx.conn, args["project_id"])
    result = _listing("datasets", datasets, _MAX_DATASETS)
    result["datasets"] = [_dataset_block(d) for d in result["datasets"]]
    return result


def _list_models(ctx: ToolContext, args: dict) -> dict:
    _authorize(ctx, args["project_id"])
    records = models.list_models_brief(ctx.conn, args["project_id"])
    result = _listing("models", records, _MAX_MODELS)
    result["models"] = [
        {
            "id": m.id,
            "name": clean_text(m.name),
            "task": m.task,
            "target": clean_text(m.target),
            "dataset_id": m.dataset_id,
            "best_model": clean_text(m.best_model),
        }
        # only when set: a chat's context is small
        | ({"aliases": list(m.aliases)} if m.aliases else {})
        | ({"description": clean_text(m.description, max_len=200)} if m.description else {})
        for m in result["models"]
    ]
    return result


# --- registration -----------------------------------------------------------

_ID = {"type": "integer", "minimum": 1, "maximum": 2**63 - 1}  # SQLite integers
_COLUMN = {"type": "string", "maxLength": 500}
_PROJECT = {"type": "string", "maxLength": 64}


def _schema(properties: dict, required: list[str]) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


for _tool in (
    Tool(
        "describe_dataset",
        "Describe a dataset: per-column kind, missing rate, statistics, the strongest "
        "correlations and, when a target is given, columns that may leak it (exact matches, "
        "and columns that predict it suspiciously well on their own). A score-based suspect "
        "may be a legitimate strong column; no score is computed for a target with more than "
        "100 classes.",
        _schema(
            {"dataset_id": _ID, "target": {**_COLUMN, "description": "optional target column"}},
            ["dataset_id"],
        ),
        True,
        _describe_dataset,
    ),
    Tool(
        "get_column_stats",
        "Statistics of one column of a dataset.",
        _schema({"dataset_id": _ID, "column": _COLUMN}, ["dataset_id", "column"]),
        True,
        _get_column_stats,
    ),
    Tool(
        "get_leaderboard",
        "The leaderboard, metrics and task of a trained model.",
        _schema({"model_id": _ID}, ["model_id"]),
        True,
        _get_leaderboard,
    ),
    Tool(
        "get_feature_importance",
        "The most important input columns of a trained model: by the trees' own split "
        "importance, recorded at training (source 'gain'), or by each column's mean absolute "
        "contribution to the predictions (source 'contributions'), which the explain job "
        "computes.",
        _schema(
            {
                "model_id": _ID,
                "source": {"type": "string", "enum": ["gain", "contributions"], "default": "gain"},
            },
            ["model_id"],
        ),
        True,
        _get_feature_importance,
    ),
    Tool(
        "get_model_diagnostics",
        "A model's training-time diagnostics, from its cross-validation predictions (so "
        "slightly optimistic): for classification the confusion matrix and per-class "
        "precision, recall and F1, and with two classes the AUC, ROC and precision-recall "
        "curves and calibration; for regression the residual histogram and residuals by decile "
        "of the prediction. Classes are referred to by index.",
        _schema({"model_id": _ID}, ["model_id"]),
        True,
        _get_model_diagnostics,
    ),
    Tool(
        "get_partial_dependence",
        "How a model's average prediction changes with one input column (partial dependence), "
        "as stored by the explain job for the most important columns; nothing is computed "
        "here. For classification the values are probabilities of each output class.",
        _schema({"model_id": _ID, "column": _COLUMN}, ["model_id", "column"]),
        True,
        _get_partial_dependence,
    ),
    Tool(
        "get_training_events",
        "The most recent progress events of a job, newest first.",
        _schema(
            {
                "job_id": _ID,
                "last_n": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            ["job_id"],
        ),
        True,
        _get_training_events,
    ),
    Tool(
        "propose_training_config",
        "Propose a training configuration for a dataset and target; the user confirms it. "
        "Set the optional settings only if the goal calls for them: "
        "max_runtime_secs; decision ('balanced': a rare class, balanced accuracy; 'cost': a miss "
        "of the class listed last (name it) costs cost_miss, a false alarm cost_false_alarm); "
        "target_transform ('log1p': a skewed target, RMSLE); sort_metric (the score the goal "
        "names: f1, qwk, rmsle, ...); group_column (a repeating id, like a customer, whose "
        "rows stay together); event_column (a column of 0 and 1, 1 when the event happened, "
        "next to a target that is the time to it, cut short where it is 0: survival); "
        "time_column (a date or time column when the rows to predict are later: the "
        "validation follows its order); base_column (the target stays near it).",
        _schema(
            {
                "dataset_id": _ID,
                "target": _COLUMN,
                "notes": {"type": "string", "maxLength": 2000},
                "max_runtime_secs": {"type": "integer", "minimum": 1},
                "decision": {"type": "string", "enum": ["argmax", "balanced", "tuned", "cost"]},
                "cost_miss": {"type": "number"},
                "cost_false_alarm": {"type": "number"},
                "target_transform": {"type": "string", "enum": ["none", "log1p", "auto"]},
                "sort_metric": {"type": "string"},
                "group_column": _COLUMN,
                "event_column": _COLUMN,
                "time_column": _COLUMN,
                "base_column": _COLUMN,
            },
            ["dataset_id", "target"],
        ),
        True,
        _propose_training_config,
    ),
    Tool(
        "find_table_links",
        "Find datasets of a project that can be joined: columns with related names and mostly "
        "the same values; 'one_row_per_key' names a dataset with one row per value (none: both "
        "repeat, so one must be summarized first). Large datasets are sampled; nothing is "
        "joined.",
        _schema({"project_id": _PROJECT}, ["project_id"]),
        True,
        _find_table_links,
    ),
    Tool(
        "propose_first_join",
        "Call this when the user asks how to combine or join the datasets: Fione picks the first "
        "join of the dataset with the column to predict, and the user confirms its card. To join "
        "two datasets the user named, call propose_join.",
        _schema({"project_id": _PROJECT, "target": _COLUMN}, ["project_id"]),
        True,
        _propose_first_join,
    ),
    Tool(
        "propose_join",
        "Call this instead of describing a join: the user confirms its card. Joins a dataset "
        "onto a base one by key columns (comma-separated). summarize: several rows per key. "
        "columns: only these, no ids or values unknown at prediction. time, other_time: only "
        "earlier rows.",
        _schema(
            {
                "dataset_id": _ID,
                "other_dataset_id": _ID,
                "key": _COLUMN,
                "other_key": {
                    **_COLUMN,
                    "description": "if named differently in the other dataset",
                },
                "summarize": {"type": "boolean"},
                "columns": {
                    "type": "string",
                    "maxLength": 4000,
                    "description": "names, comma-separated",
                },
                "time": _COLUMN,
                "other_time": _COLUMN,
                "span": {"type": "number", "minimum": 0},
                "notes": {"type": "string", "maxLength": 2000},
            },
            ["dataset_id", "other_dataset_id"],
        ),
        True,
        _propose_join,
    ),
    Tool(
        "list_projects",
        "The projects the user can read, with the number of datasets and models in each.",
        _schema({}, []),
        True,
        _list_projects,
    ),
    Tool(
        "list_datasets",
        "The datasets of a project: id, name, type and size.",
        _schema({"project_id": _PROJECT}, ["project_id"]),
        True,
        _list_datasets,
    ),
    Tool(
        "list_models",
        "The trained models of a project, newest first: id, name, task, target, the dataset "
        "they were trained on and the best model.",
        _schema({"project_id": _PROJECT}, ["project_id"]),
        True,
        _list_models,
    ),
):
    register(_tool)
