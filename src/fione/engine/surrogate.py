"""A small decision tree that imitates a model: a few rules that say roughly how it decides, and
how often they agree with it."""

import numpy as np
import pandas as pd
from sklearn.tree import DecisionTreeClassifier, DecisionTreeRegressor

DEPTH = 3
MAX_CATEGORIES = 20  # most values of a column that is not numbers
MIN_ROWS = 20
CELLS = 10_000_000  # rows x inputs the tree is fitted to (40 MB): fewer rows of a wide table
_LARGEST = np.finfo(np.float32).max  # the trees compare in float32


def _numbers(values: pd.Series) -> np.ndarray:
    """A column of numbers as floats; missing where no float32 holds it."""
    numbers = values.to_numpy(dtype=float, na_value=np.nan)
    return np.where(np.abs(numbers) <= _LARGEST, numbers, np.nan)


def _text(values: pd.Series) -> pd.Series:
    return values.astype(object).where(values.notna(), None).map(str, na_action="ignore")


def _inputs(rows: pd.DataFrame) -> tuple[list[tuple], list[str]]:
    """What each input of the tree is (column, value or None) and the columns left out."""
    inputs, left_out = [], []
    for name in rows.columns:
        values = rows[name]
        if pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values):
            inputs.append((name, None))
            continue
        found = _text(values).value_counts()
        if pd.api.types.is_datetime64_any_dtype(values) or len(found) > MAX_CATEGORIES:
            left_out.append(name)
            continue
        inputs += [(name, value) for value in found.index]
    return inputs, left_out


def _view(rows: pd.DataFrame, inputs: list[tuple]) -> np.ndarray:
    """The values of ``inputs`` on ``rows`` as float32, which the trees compare in, written
    into one array."""
    x = np.empty((len(rows), len(inputs)), dtype=np.float32)
    text, of = None, None
    for at, (name, value) in enumerate(inputs):
        if value is None:
            x[:, at] = _numbers(rows[name])
            continue
        if name != of:
            text, of = _text(rows[name]), name
        x[:, at] = text == value
    return x


def _between(low: float, high: float) -> str:
    """The shortest number from ``low`` up to, not including, ``high``, so that "at most this"
    parts the rows as the tree does (which compares rounded, float32 values)."""
    middle = low + (high - low) / 2
    for digits in range(1, 18):
        number = float(f"{middle:.{digits}g}")
        if low <= number < high:
            break
    else:
        number = low
    if abs(number) >= 1e16 or 0 < abs(number) < 1e-6:
        return repr(number)
    return np.format_float_positional(number, trim="-")


def surrogate_tree(rows: pd.DataFrame, predicted: pd.Series, classification: bool) -> dict | None:
    """The tree fitted to what the model ``predicted`` for ``rows``: ``tree`` (nested nodes),
    ``fidelity`` on rows it was not fitted to (the share of equal classes, or R²; None where
    every number predicted is the same), ``rows`` (those it was made from: a sample where rows
    x inputs would pass ``CELLS``) and ``left_out``. None with too few rows or
    no column a tree can read. A split on numbers has its ``threshold`` as text, or None where
    it parts the rows with a value (left or right, by ``gaps_left``) from the empty ones."""
    inputs, left_out = _inputs(rows)
    if len(rows) < MIN_ROWS or not inputs:
        return None
    count = max(MIN_ROWS, CELLS // len(inputs))
    if count < len(rows):
        kept = np.sort(np.random.default_rng(0).choice(len(rows), count, replace=False))
        rows, predicted = rows.iloc[kept], predicted.iloc[kept]
    x = _view(rows, inputs)
    order = np.random.default_rng(0).permutation(len(rows))
    held = order[: len(rows) * 3 // 10]
    fitted = order[len(held) :]
    if classification:
        labels, y = np.unique(predicted.astype(str).to_numpy(), return_inverse=True)
        model = DecisionTreeClassifier
    else:
        labels, y = None, predicted.to_numpy(dtype=float)
        model = DecisionTreeRegressor
    leaf = max(5, len(fitted) // 100)
    fit = model(max_depth=DEPTH, min_samples_leaf=leaf, random_state=0).fit(x[fitted], y[fitted])

    guessed = fit.predict(x[held])
    if classification:
        fidelity = float((guessed == y[held]).mean())
    else:
        spread = float(y.var())  # of all rows: the held ones alone may all be the same
        fidelity = 1 - float(((y[held] - guessed) ** 2).mean()) / spread if np.ptp(y) else None
    tree = fit.tree_
    reached = fit.decision_path(x).toarray().astype(bool)  # rows x nodes

    def node(at: int) -> dict:
        if tree.children_left[at] == -1:
            found = {"rows": int(tree.n_node_samples[at])}
            if classification:
                shares = tree.value[at][0] / tree.value[at][0].sum()
                best = int(shares.argmax())
                label = str(labels[int(fit.classes_[best])])
                return found | {"value": label, "share": float(shares[best])}
            return found | {"value": float(tree.value[at][0][0])}
        name, value = inputs[tree.feature[at]]
        left, right = tree.children_left[at], tree.children_right[at]
        threshold, gaps_left = None, None
        if value is None:
            column = _numbers(rows[name])  # as given: ``x`` has them rounded to float32
            below, above = (column[reached[:, side] & ~np.isnan(column)] for side in (left, right))
            gaps_left = bool(tree.missing_go_to_left[at])
            if len(below) and len(above):
                threshold = _between(float(below.max()), float(above.min()))
            else:
                gaps_left = not len(below)
        return {
            "column": name,
            "category": value,
            "threshold": threshold,
            "gaps_left": gaps_left,
            "left": node(left),
            "right": node(right),
        }

    return {"tree": node(0), "fidelity": fidelity, "rows": len(rows), "left_out": left_out}
