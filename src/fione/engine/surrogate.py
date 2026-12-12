"""A small decision tree that imitates a model: a few rules that say roughly how it decides, and
how often they agree with it."""

import numpy as np
import pandas as pd
from sklearn.tree import DecisionTreeClassifier, DecisionTreeRegressor

DEPTH = 3
MAX_CATEGORIES = 20  # most values of a column that is not numbers
MIN_ROWS = 20


def _view(rows: pd.DataFrame) -> tuple[np.ndarray, list[tuple], list[str]]:
    """The inputs as floats, what each of them is (column, value or None) and the columns left
    out."""
    arrays, inputs, left_out = [], [], []
    for name in rows.columns:
        values = rows[name]
        if pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values):
            numbers = values.to_numpy(dtype=float, na_value=np.nan)
            arrays.append(np.where(np.isfinite(numbers), numbers, np.nan))
            inputs.append((name, None))
            continue
        text = values.astype(object).where(values.notna(), None).map(str, na_action="ignore")
        found = text.value_counts()
        if pd.api.types.is_datetime64_any_dtype(values) or len(found) > MAX_CATEGORIES:
            left_out.append(name)
            continue
        for value in found.index:
            arrays.append((text == value).to_numpy(dtype=float))
            inputs.append((name, value))
    x = np.column_stack(arrays) if arrays else np.empty((len(rows), 0))
    return x, inputs, left_out


def surrogate_tree(rows: pd.DataFrame, predicted: pd.Series, classification: bool) -> dict | None:
    """The tree fitted to what the model ``predicted`` for ``rows``: ``tree`` (nested nodes),
    ``fidelity`` on rows it was not fitted to (the share of equal classes, or R²; None where
    every prediction is the same), ``rows`` and ``left_out``. None with too few rows or no
    column a tree can read."""
    x, inputs, left_out = _view(rows)
    if len(rows) < MIN_ROWS or not inputs:
        return None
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
        spread = float(((y[held] - y[held].mean()) ** 2).sum())
        fidelity = 1 - float(((y[held] - guessed) ** 2).sum()) / spread if spread > 0 else None
    tree = fit.tree_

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
        return {
            "column": name,
            "category": value,
            "threshold": float(tree.threshold[at]),
            "gaps_left": bool(tree.missing_go_to_left[at]) if value is None else None,
            "left": node(tree.children_left[at]),
            "right": node(tree.children_right[at]),
        }

    return {"tree": node(0), "fidelity": fidelity, "rows": len(rows), "left_out": left_out}
