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
            text = values.astype(object).where(values.notna(), None).map(str, na_action="ignore")
            codes = pd.Index(categories[name]).get_indexer(text)
            out[:, i] = np.where(codes >= 0, codes, np.nan)
        elif pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values):
            out[:, i] = values.to_numpy(dtype=float, na_value=np.nan)
        else:
            raise ModuleError(f"column '{name}' must hold numbers")
    return out


def _fit(x, y, categorical: list[int], binary: bool, seed: int) -> lgb.Booster:
    # on few rows, starting and synchronising many threads costs more than they share
    threads = min(os.cpu_count() or 1, 4) if len(y) < 20_000 else 0  # 0: all
    params = {
        "objective": "binary" if binary else "regression",
        "learning_rate": 0.05,
        "num_leaves": 15,
        "min_data_in_leaf": max(10, len(y) // 100),
        "seed": seed,
        "deterministic": True,
        "num_threads": threads,
        "verbosity": -1,
    }
    data = lgb.Dataset(x, y, categorical_feature=categorical, params={"verbosity": -1})
    return lgb.train(params, data, _ROUNDS)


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
    columns = params["columns"] or [str(c) for c in df.columns if c not in (target, treatment)]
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
    state = {"type": "uplift", "columns": columns, "categories": categories}
    for given, key in ((True, "treated"), (False, "control")):
        group = treated == given
        for k in range(_FOLDS):
            rows = group & (fold != k)
            model = _fit(x[rows], y[rows], categorical, binary, params["seed"])
            scored[given][fold == k] = model.predict(x[fold == k])
        model = _fit(x[group], y[group], categorical, binary, params["seed"])
        state[key] = model.model_to_string()
    result = _result(df, scored[True], scored[False], params["output_columns"])
    return ModuleOutput(result, state)


def uplift_predict(df, params, ctx):
    state = ctx.state
    if not isinstance(state, dict) or state.get("type") != "uplift":
        raise ModuleError("the model is not an uplift model")
    try:
        columns, categories = state["columns"], state["categories"]
        models = [lgb.Booster(model_str=state[key]) for key in ("treated", "control")]
        if any(model.num_feature() != len(columns) for model in models):
            raise ValueError
    except (KeyError, TypeError, ValueError, lgb.basic.LightGBMError):
        raise ModuleError("the model state is damaged") from None
    x = _matrix(df, columns, categories)
    with_, without = (model.predict(x) for model in models)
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
