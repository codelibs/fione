"""Fairness: how predictions differ between the groups of a column, which the model need not have
read."""

import numpy as np
import pandas as pd

from fione.modules.registry import Module, ModuleError, ModuleOutput, register

MAX_GROUPS = 100
FEW_ROWS = 30  # under this a group's figures may well be chance
_EMPTY = "(empty)"
_NAME = {"type": "string"}


def _column(df: pd.DataFrame, name: str) -> pd.Series:
    if name not in df.columns:
        raise ModuleError(f"unknown columns: ['{name}']")
    return df[name]


def _numbers(values: pd.Series, name: str) -> np.ndarray:
    """A column of numbers, gaps as NaN."""
    kind = pd.api.types
    if not (kind.is_numeric_dtype(values) or kind.is_bool_dtype(values)):
        raise ModuleError(
            f"column '{name}' holds text: give 'positive', the class to look at, "
            "or choose columns of numbers"
        )
    numbers = values.to_numpy(dtype=float, na_value=np.nan)
    return np.where(np.isfinite(numbers), numbers, np.nan)


def _is(values: pd.Series, label: str) -> np.ndarray:
    """Where ``values`` is the class written ``label`` (1 is 1.0, true is True)."""
    kind = pd.api.types
    if kind.is_bool_dtype(values):
        found = values.astype(object).map(lambda v: str(v).lower(), na_action="ignore")
        return (found == label.strip().lower()).to_numpy(dtype=bool, na_value=False)
    if kind.is_numeric_dtype(values):
        try:
            number = float(label)
        except ValueError:
            return np.zeros(len(values), dtype=bool)
        return (values == number).to_numpy(dtype=bool, na_value=False)
    return (values.astype(object).map(str, na_action="ignore") == label).to_numpy(dtype=bool)


def _mean(values: np.ndarray) -> float:
    return float(values.mean()) if len(values) else np.nan


def _same(a: pd.Series, b: pd.Series) -> np.ndarray:
    """Where two columns of classes agree."""
    if pd.api.types.is_numeric_dtype(a) and pd.api.types.is_numeric_dtype(b):
        return a.to_numpy(dtype=float, na_value=np.nan) == b.to_numpy(dtype=float, na_value=np.nan)
    left, right = (v.astype(object).map(str, na_action="ignore") for v in (a, b))
    return (left == right).to_numpy(dtype=bool)


def fairness(df, params, ctx):
    group = _column(df, params["group"])
    name = params.get("prediction") or "predict"
    predicted = _column(df, name)
    if predicted.isna().any():
        raise ModuleError(f"column '{name}' must have a value on every row")
    truth = _column(df, params["target"]) if params.get("target") else None
    positive = params.get("positive")
    labels = group.astype(object).map(str, na_action="ignore").fillna(_EMPTY).to_numpy()
    groups = sorted(set(labels))
    if len(groups) > MAX_GROUPS:
        raise ModuleError(
            f"column '{params['group']}' has {len(groups):,} groups, more than {MAX_GROUPS}: "
            "put its values into fewer classes first (Binning or Calc)"
        )

    if positive:
        chosen = _is(predicted, positive)
        if truth is not None:
            known = truth.notna().to_numpy()
            actual = _is(truth, positive)
            right = _same(predicted, truth)
        if not chosen.any() and (truth is None or not actual.any()):
            raise ModuleError(f"no row holds '{positive}' in the columns looked at")
    else:
        guess = _numbers(predicted, name)
        if truth is not None:
            value = _numbers(truth, params["target"])
            known = ~np.isnan(value)

    found = []
    for label in groups:
        rows = labels == label
        row = {"group": label, "rows": int(rows.sum()), "share": float(rows.mean())}
        if positive:
            row["selection_rate"] = float(chosen[rows].mean())
            if truth is not None:
                of = rows & known
                row["actual_rate"] = _mean(actual[of])
                row["true_positive_rate"] = _mean(chosen[of & actual])
                row["false_positive_rate"] = _mean(chosen[of & ~actual])
                row["accuracy"] = _mean(right[of])
        else:
            row["mean_prediction"] = _mean(guess[rows])
            if truth is not None:
                of = rows & known
                error = guess[of] - value[of]
                row["mean_actual"] = _mean(value[of])
                row["mean_error"] = _mean(error)
                row["rmse"] = float(np.sqrt(_mean(error**2)))
        row["few_rows"] = bool(rows.sum() < FEW_ROWS)
        found.append(row)
    result = pd.DataFrame(found)

    note = {"kind": "fairness"}
    if not positive:
        note["message"] = f"{len(groups)} groups compared"
    else:
        rates = result["selection_rate"].to_numpy()
        ratios = rates / rates.max() if len(groups) > 1 and rates.max() > 0 else rates * np.nan
        result.insert(result.columns.get_loc("selection_rate") + 1, "ratio_to_highest", ratios)
        if len(groups) < 2:
            note["message"] = "only one group: nothing to compare"
        elif not rates.max() > 0:
            note["message"] = f"no group has a row predicted '{positive}'"
        else:
            low, high = int(ratios.argmin()), int(rates.argmax())
            note["message"] = (
                f"lowest ratio of selection rates {ratios[low]:.3g}: group '{groups[low]}' "
                f"against '{groups[high]}', the highest"
            )
            if result["few_rows"][[low, high]].any():
                note["message"] += f" (one has under {FEW_ROWS} rows, so it may be chance)"
            note["lowest_ratio"] = float(ratios[low])
    return ModuleOutput(result, notes=(note,))


register(
    Module(
        "fairness",
        "Fairness by group",
        "frame",
        {
            "type": "object",
            "properties": {
                "group": _NAME,
                "prediction": _NAME | {"default": "predict"},
                "target": _NAME,
                "positive": _NAME,
            },
            "required": ["group"],
        },
        fairness,
    )
)
