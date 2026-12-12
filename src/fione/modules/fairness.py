"""Fairness: how predictions differ between the groups of a column, which the model need not have
read."""

import re

import numpy as np
import pandas as pd

from fione.modules.registry import Module, ModuleError, ModuleOutput, register

MAX_GROUPS = 100
FEW_ROWS = 30  # under this a group's figures may well be chance
_EMPTY = "(empty)"
_NAME = {"type": "string"}
_WHOLE = re.compile(r"(-?(?:0|[1-9][0-9]*))(?:\.0*)?")  # not "01", which is a code of its own


def _column(df: pd.DataFrame, name: str) -> pd.Series:
    if name not in df.columns:
        raise ModuleError(f"unknown columns: ['{name}']")
    return df[name]


def _numbers(values: pd.Series, name: str) -> np.ndarray:
    """A column of numbers, gaps (and infinities) as NaN."""
    kind = pd.api.types
    if not (kind.is_numeric_dtype(values) or kind.is_bool_dtype(values)):
        raise ModuleError(
            f"column '{name}' does not hold numbers: give 'positive', the class to look at, "
            "or choose columns of numbers"
        )
    numbers = values.to_numpy(dtype=float, na_value=np.nan)
    return np.where(np.isfinite(numbers), numbers, np.nan)


def _class(value) -> str:
    """One way to write a class, however a column holds it: true is 1, and 1.0 is 1."""
    if isinstance(value, bool | np.bool_):
        return "1" if value else "0"
    if isinstance(value, int | np.integer):
        return str(int(value))
    if isinstance(value, float | np.floating):
        return str(int(value)) if value.is_integer() else repr(float(value))
    text = str(value)
    if text.lower() in ("true", "false"):
        return "1" if text.lower() == "true" else "0"
    whole = _WHOLE.fullmatch(text)
    return whole[1] if whole else text


def _classes(values: pd.Series) -> np.ndarray:
    """The classes of a column, None for gaps."""
    found = values.astype(object).map(_class, na_action="ignore")
    return found.where(values.notna(), None).to_numpy(dtype=object)


def _mean(values: np.ndarray) -> float:
    return float(values.mean()) if len(values) else np.nan


def fairness(df, params, ctx):
    group = _column(df, params["group"])
    name = params.get("prediction") or "predict"
    predicted = _column(df, name)
    if predicted.isna().any():
        raise ModuleError(f"column '{name}' must have a value on every row")
    truth = _column(df, params["target"]) if params.get("target") else None
    positive = params.get("positive")
    held = group.astype(object).map(str, na_action="ignore")
    empty = _EMPTY
    while empty in set(held.dropna()):  # a value of the column's own
        empty = f"({empty})"
    labels = held.where(group.notna(), empty).to_numpy(dtype=object)
    groups = sorted(set(labels))
    if len(groups) > MAX_GROUPS:
        raise ModuleError(
            f"column '{params['group']}' has {len(groups):,} groups, more than {MAX_GROUPS}: "
            "put its values into fewer classes first (with a calculated column, say)"
        )

    if positive:
        wanted = _class(positive)
        classes = _classes(predicted)
        chosen = classes == wanted
        if truth is not None:
            known = truth.notna().to_numpy()
            true_classes = _classes(truth)
            actual = true_classes == wanted
            right = classes == true_classes
        if not chosen.any() and (truth is None or not actual.any()):
            raise ModuleError(f"no row holds '{positive}' in the columns looked at")
    else:
        guess = _numbers(predicted, name)
        if np.isnan(guess).any():
            raise ModuleError(f"column '{name}' must have a finite number on every row")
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
    one_sided = bool(positive) and truth is not None and chosen.any() != actual[known].any()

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
        elif ratios.min() == 1:
            note["message"] = f"every group is predicted '{positive}' at the same rate"
            note["lowest_ratio"] = 1.0
        else:
            low, high = int(ratios.argmin()), int(rates.argmax())
            note["message"] = (
                f"lowest ratio of selection rates {ratios[low]:.3g}: group '{groups[low]}' "
                f"against '{groups[high]}', the highest"
            )
            if result["few_rows"][[low, high]].any():
                note["message"] += f" (one has under {FEW_ROWS} rows, so it may be chance)"
            note["lowest_ratio"] = float(ratios[low])
    if one_sided:
        note["message"] += (
            f". Only one of '{name}' and '{params['target']}' holds '{positive}': check that "
            "both write the classes the same way"
        )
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
