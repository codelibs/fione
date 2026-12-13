"""Uplift: whom an action changes most, learned from rows where some were given it and some not,
and how good a ranking of rows by that effect is."""

import os

import lightgbm as lgb
import numpy as np
import pandas as pd

from fione.modules.registry import Module, ModuleError, ModuleOutput, pick_columns, register

MIN_GROUP_ROWS = 20  # fewest rows with the action, and without it
MAX_CATEGORIES = 1000  # most values of a text column
_FOLDS = 5
_ROUNDS = 100
_LEAVES = 15
_MISSING = {"None": 0, "Zero": 1, "NaN": 2}  # which values take a split's default side
_ZERO = 1e-35  # as LightGBM reads a zero
_NODE_KEYS = ("feature", "threshold", "left", "right", "value", "missing", "default_left")
_POINTS = 101  # of the curve: every 1 % of the rows
_NAME = {"type": "string"}
_NAMES = {"type": "array", "items": {"type": "string"}, "maxItems": 1000, "default": []}
_SEED = {"type": "integer", "minimum": 0, "maximum": 2**31 - 1, "default": 0}


def _column(df: pd.DataFrame, name: str) -> pd.Series:
    if name not in df.columns:
        raise ModuleError(f"unknown columns: ['{name}']")
    return df[name]


def _numbers(df: pd.DataFrame, name: str) -> np.ndarray:
    """``name`` as numbers on every row; booleans count as 0 and 1."""
    values = _column(df, name)
    if not (pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values)):
        raise ModuleError(f"column '{name}' must hold numbers (Calc can make a 0/1 column)")
    numbers = values.to_numpy(dtype=float, na_value=np.nan)
    if not np.isfinite(numbers).all():
        raise ModuleError(f"column '{name}' must have a value on every row")
    return numbers


def _treated(df: pd.DataFrame, name: str) -> np.ndarray:
    values = _numbers(df, name)
    if not np.isin(values, (0, 1)).all():
        raise ModuleError(f"column '{name}' must hold 1 (given the action) and 0 (not given)")
    treated = values == 1
    if min(treated.sum(), (~treated).sum()) < MIN_GROUP_ROWS:
        raise ModuleError(
            f"at least {MIN_GROUP_ROWS} rows with the action and {MIN_GROUP_ROWS} without it "
            "are needed"
        )
    return treated


def _is_text(values: pd.Series) -> bool:
    kind = pd.api.types
    if kind.is_numeric_dtype(values) or kind.is_bool_dtype(values):
        return False
    return kind.is_string_dtype(values) or isinstance(values.dtype, pd.CategoricalDtype)


def _readable(values: pd.Series) -> bool:
    """Whether the models can read a column no one named: numbers, or text of few enough
    values."""
    if pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values):
        return True
    return _is_text(values) and values.nunique() <= MAX_CATEGORIES


def _matrix(df: pd.DataFrame, columns: list[str], categories: dict) -> np.ndarray:
    """The inputs as floats: a text column as the position of its value in ``categories``, and a
    gap or a value not learned as NaN."""
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ModuleError(f"missing columns: {missing}")
    out = np.empty((len(df), len(columns)))
    for i, name in enumerate(columns):
        values = df[name]
        if name in categories:
            found = values.dropna()
            whole = pd.api.types.is_float_dtype(values) and (found % 1 == 0).all()
            if whole and (found.abs() <= 2**53).all():  # beyond, a float is no exact integer
                values = values.astype("Int64")  # whole numbers read as 1, not 1.0
            text = values.astype(object).where(values.notna(), None).map(str, na_action="ignore")
            codes = pd.Index(categories[name]).get_indexer(text)
            out[:, i] = np.where(codes >= 0, codes, np.nan)
        elif pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values):
            out[:, i] = values.to_numpy(dtype=float, na_value=np.nan)
        else:
            raise ModuleError(f"column '{name}' must hold numbers")
    return out


def _fit(x, y, categorical: list[int], binary: bool, seed: int) -> lgb.Booster:
    params = {
        "objective": "binary" if binary else "regression",
        "learning_rate": 0.05,
        "num_leaves": _LEAVES,
        "min_data_in_leaf": max(10, len(y) // 100),
        "seed": seed,
        "deterministic": True,
        # module jobs run beside each other, and few rows do not pay for many threads
        "num_threads": min(os.cpu_count() or 1, 4),
        "verbosity": -1,
    }
    data = lgb.Dataset(x, y, categorical_feature=categorical, params={"verbosity": -1})
    return lgb.train(params, data, _ROUNDS)


# The models are kept as arrays of their nodes and read here: LightGBM ends the process, loops or
# reads out of bounds on a model text that was damaged.


def _trees(booster: lgb.Booster) -> list[dict]:
    """Every tree of ``booster`` as lists over its nodes, a parent before its children."""
    trees = []
    for info in booster.dump_model()["tree_info"]:
        tree = {key: [] for key in (*_NODE_KEYS, "categories")}
        pending = [(info["tree_structure"], None, None)]
        while pending:
            node, parent, side = pending.pop()
            at = len(tree["feature"])
            if parent is not None:
                tree[side][parent] = at
            leaf = "split_feature" not in node
            equals = not leaf and node["decision_type"] == "=="
            tree["feature"].append(-1 if leaf else node["split_feature"])
            tree["threshold"].append(0.0 if leaf or equals else node["threshold"])
            tree["categories"].append(
                [int(v) for v in node["threshold"].split("||")] if equals else None
            )
            tree["left"].append(-1)
            tree["right"].append(-1)
            tree["value"].append(node["leaf_value"] if leaf else 0.0)
            tree["missing"].append(0 if leaf else _MISSING[node["missing_type"]])
            tree["default_left"].append(0 if leaf else int(node["default_left"]))
            if not leaf:
                pending.append((node["left_child"], at, "left"))
                pending.append((node["right_child"], at, "right"))
        trees.append(tree)
    return trees


def _checked(tree: dict, width: int) -> dict:
    """A stored tree as arrays, or ``ValueError`` where a fit could not have made it."""
    kinds = {"threshold": float, "value": float}
    nodes = {key: np.asarray(tree[key], dtype=kinds.get(key)) for key in _NODE_KEYS}
    count = len(tree["categories"])
    if not 0 < count < 2 * _LEAVES or any(a.shape != (count,) for a in nodes.values()):
        raise ValueError
    left, right, feature = nodes["left"], nodes["right"], nodes["feature"]
    if not all(np.issubdtype(a.dtype, np.integer) for a in (left, right, feature)):
        raise ValueError
    inner = feature != -1
    children = np.concatenate([left[inner], right[inner]])
    parents = np.tile(np.arange(count)[inner], 2)
    if not (
        ((feature >= 0) & (feature < width))[inner].all()
        and ((children > parents) & (children < count)).all()
        and len(np.unique(children)) == len(children)  # one parent each
    ):
        raise ValueError
    nodes["categories"] = [
        None if found is None else np.asarray([int(v) for v in found])
        for found in tree["categories"]
    ]
    return nodes


def _predict(x: np.ndarray, trees: list[dict], binary: bool) -> np.ndarray:
    """What the model of ``trees`` predicts for the rows of ``x``, as LightGBM does."""
    total = np.zeros(len(x))
    for tree in trees:
        pending = [(0, np.arange(len(x)))]
        while pending:
            node, rows = pending.pop()
            feature = tree["feature"][node]
            if feature == -1:
                total[rows] += tree["value"][node]
                continue
            values = x[rows, feature]
            categories = tree["categories"][node]
            if categories is not None:
                low = np.isin(np.trunc(values), categories)  # a gap goes right
            else:
                missing = tree["missing"][node]
                if missing != _MISSING["NaN"]:
                    values = np.where(np.isnan(values), 0.0, values)
                default = np.isnan(values)
                if missing == _MISSING["Zero"]:
                    default = np.abs(values) <= _ZERO
                elif missing == _MISSING["None"]:
                    default = np.zeros(len(values), dtype=bool)
                low = np.where(
                    default, bool(tree["default_left"][node]), values <= tree["threshold"][node]
                )
            pending.append((tree["left"][node], rows[low]))
            pending.append((tree["right"][node], rows[~low]))
    return 1 / (1 + np.exp(-total)) if binary else total


def _result(df: pd.DataFrame, with_: np.ndarray, without: np.ndarray, names) -> pd.DataFrame:
    result = pd.DataFrame(
        {"uplift": with_ - without, "outcome_if_treated": with_, "outcome_if_not": without}
    )
    if not names:
        return result
    return pd.concat([result, df[pick_columns(df, names)].reset_index(drop=True)], axis=1)


def uplift_train(df, params, ctx):
    target, treatment = params["target"], params["treatment"]
    if target == treatment:
        raise ModuleError("target and treatment must be two columns")
    treated = _treated(df, treatment)
    y = _numbers(df, target)
    if len(np.unique(y)) < 2:
        raise ModuleError(f"column '{target}' has one value only")
    binary = bool(np.isin(y, (0, 1)).all())
    columns, notes = params["columns"], ()
    if not columns:  # (a named column that cannot be read is refused instead)
        others = [str(c) for c in df.columns if c not in (target, treatment)]
        columns = [c for c in others if _readable(df[c])]
        if left_out := [c for c in others if c not in columns]:
            message = (
                f"left out {', '.join(left_out)}: only numbers and text of at most "
                f"{MAX_CATEGORIES:,} values are read"
            )
            notes = ({"message": message, "kind": "columns_left_out", "columns": left_out},)
    pick_columns(df, columns)
    if {target, treatment} & set(columns):
        raise ModuleError("the target and the treatment cannot be inputs")
    if not columns:
        raise ModuleError("there is no input column")
    categories = {}
    for name in columns:
        if _is_text(df[name]):
            values = sorted(df[name].dropna().astype(str).unique())
            if len(values) > MAX_CATEGORIES:
                raise ModuleError(
                    f"column '{name}' has over {MAX_CATEGORIES:,} values; leave it out with "
                    "the 'columns' parameter"
                )
            categories[name] = values
    x = _matrix(df, columns, categories)
    categorical = [i for i, name in enumerate(columns) if name in categories]

    # the training rows are scored by models that did not learn from them, so the ranking
    # can be measured on them
    rng = np.random.default_rng(params["seed"])
    fold = np.empty(len(df), dtype=int)
    for group in (treated, ~treated):
        fold[group] = rng.permutation(np.arange(group.sum()) % _FOLDS)
    scored = {True: np.empty(len(df)), False: np.empty(len(df))}
    state = {"type": "uplift", "columns": columns, "categories": categories, "binary": binary}
    for given, key in ((True, "treated"), (False, "control")):
        group = treated == given
        for k in range(_FOLDS):
            rows = group & (fold != k)
            model = _fit(x[rows], y[rows], categorical, binary, params["seed"])
            scored[given][fold == k] = model.predict(x[fold == k])
        model = _fit(x[group], y[group], categorical, binary, params["seed"])
        state[key] = _trees(model)
    result = _result(df, scored[True], scored[False], params["output_columns"])
    return ModuleOutput(result, state, notes)


def _stored(state: dict) -> tuple[list[str], dict, bool, list[list[dict]]]:
    """The inputs, their categories and the two models of a stored state."""
    try:
        columns, categories, binary = state["columns"], state["categories"], state["binary"]
        if not (
            isinstance(columns, list)
            and all(isinstance(c, str) for c in columns)
            and isinstance(categories, dict)
            and all(
                isinstance(values, list)
                and all(isinstance(v, str) for v in values)
                and len(set(values)) == len(values)
                for values in categories.values()
            )
            and type(binary) is bool
        ):
            raise ValueError
        models = []
        for key in ("treated", "control"):
            if not 0 < len(state[key]) <= _ROUNDS:
                raise ValueError
            models.append([_checked(tree, len(columns)) for tree in state[key]])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ModuleError("the model state is damaged") from None
    return columns, categories, binary, models


def uplift_predict(df, params, ctx):
    state = ctx.state
    if not isinstance(state, dict) or state.get("type") != "uplift":
        raise ModuleError("the model is not an uplift model")
    columns, categories, binary, models = _stored(state)
    x = _matrix(df, columns, categories)
    with_, without = (_predict(x, trees, binary) for trees in models)
    return ModuleOutput(_result(df, with_, without, params["output_columns"]))


def uplift_curve(df, params, ctx):
    treated = _treated(df, params["treatment"])
    y = _numbers(df, params["target"])
    score = _numbers(df, params["score"])
    order = np.argsort(-score, kind="stable")
    score, y, treated = score[order], y[order], treated[order]
    # one point after the last row of each score, so that rows of equal score have no order
    ends = np.flatnonzero(np.r_[score[1:] != score[:-1], True])
    n_t, n_c, y_t, y_c = (
        np.r_[0.0, np.cumsum(v)[ends]] for v in (treated, ~treated, y * treated, y * ~treated)
    )
    rows = n_t + n_c
    mean_t = np.divide(y_t, n_t, out=np.zeros_like(y_t), where=n_t > 0)
    mean_c = np.divide(y_c, n_c, out=np.zeros_like(y_c), where=n_c > 0)
    uplift = np.where((n_t > 0) & (n_c > 0), mean_t - mean_c, 0.0)
    qini = np.where(n_c > 0, y_t - mean_c * n_t, 0.0)

    share = rows / rows[-1]
    auuc = np.trapezoid(uplift * share, share)
    coefficient = np.trapezoid(qini - share * qini[-1], share) / n_t[-1]
    at = np.linspace(0, 1, _POINTS)
    result = pd.DataFrame(
        {
            "share_targeted": at,
            "rows": np.rint(at * rows[-1]).astype(np.int64),
            "uplift": np.interp(at, share, uplift),
            "qini": np.interp(at, share, qini),
            "qini_random": at * qini[-1],
        }
    )
    message = (
        f"AUUC {auuc:.6g}, Qini coefficient {coefficient:.6g} (0 for rows in random order, "
        "higher when the rows ranked first gain more from the action)"
    )
    note = {
        "message": message,
        "kind": "uplift_curve",
        "auuc": float(auuc),
        "qini_coefficient": float(coefficient),
    }
    return ModuleOutput(result, notes=(note,))


def _schema(properties: dict, required: tuple[str, ...]) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


for module in (
    Module(
        "uplift_train",
        "Uplift (train)",
        "train",
        _schema(
            {
                "target": _NAME,
                "treatment": _NAME,
                "columns": _NAMES,
                "output_columns": _NAMES,
                "seed": _SEED,
            },
            ("target", "treatment"),
        ),
        uplift_train,
    ),
    Module(
        "uplift_predict",
        "Uplift (predict)",
        "predict",
        _schema(
            {"module_model_id": {"type": "integer", "minimum": 1}, "output_columns": _NAMES},
            ("module_model_id",),
        ),
        uplift_predict,
    ),
    Module(
        "uplift_curve",
        "Uplift curve",
        "frame",
        _schema(
            {"score": _NAME, "treatment": _NAME, "target": _NAME},
            ("score", "treatment", "target"),
        ),
        uplift_curve,
    ),
):
    register(module)
