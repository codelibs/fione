"""K-means, Gaussian mixture and low-rank projection.

Missing values are not modelled: a gap is filled with the column mean found in training (the
mean is part of the state). Only integer and float columns are used; name the ones to use in
``columns``. Without names, every number column is used but those that are an id (a different
whole number on every row, as the data profile calls an id) or hold one value; a note names
them. The state is plain JSON and ``*_predict`` applies it with numpy alone, through the same
function the train module uses for its own output, so both give identical results.
"""

import warnings

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.decomposition import NMF, TruncatedSVD
from sklearn.ensemble import IsolationForest
from sklearn.exceptions import ConvergenceWarning
from sklearn.mixture import BayesianGaussianMixture, GaussianMixture
from sklearn.preprocessing import PowerTransformer

from fione.data.profile import _infer_kind
from fione.modules.registry import (
    Module,
    ModuleError,
    ModuleOutput,
    numeric_matrix,
    pick_columns,
    register,
)

_NAMES = {
    "type": "array",
    "items": {"type": "string"},
    "maxItems": 1000,
    "default": [],
    "column_of": "dataset",
}
_SEED = {"type": "integer", "minimum": 0, "maximum": 2**31 - 1, "default": 0}
_MODEL = {"type": "integer", "minimum": 1}
_NMF_SWEEPS = 200
_NMF_TOLERANCE = 1e-10
# A mixture is fitted on at most this many rows (a seeded sample; every row is then assigned): on
# 98,000 rows of 14 columns the fit took 15 s with n_init 3, and the time grows with the rows.
MIXTURE_FIT_ROWS = 200_000
# Numbers in the covariances of a full mixture (k x columns x columns), at most: the saved state
# stays well under its 8 MB, and a diagonal mixture has many fewer.
MIXTURE_MAX_COVARIANCE = 250_000
# Iterative imputation regresses each column on the others: its time grows with the square of the
# columns and more, so they are limited and the regressions fitted on a seeded sample of the rows.
IMPUTE_MAX_COLUMNS = 200
IMPUTE_FIT_ROWS = 50_000
_IMPUTE_RIDGE = 1.0  # the penalty on the standardised columns
_IMPUTE_TOLERANCE = 1e-4  # of a column's spread: rounds stop when no fill moves more


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


_LISTED_COLUMNS = 10  # columns a note names, the others counted


def _chosen(df: pd.DataFrame, names: list[str]) -> tuple[list[str], np.ndarray, tuple[dict, ...]]:
    """The columns to use as a float matrix, and notes naming the columns left out: with no
    ``names``, only the number columns are read, and of those an id or a column of one value says
    nothing of which rows are alike (and an id would group the rows by their order). Named
    columns are used as they are."""
    if names:
        return (*numeric_matrix(df, names), ())
    numbers = [
        c
        for c in df.columns
        if pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_bool_dtype(df[c])
    ]
    if not numbers:
        raise ModuleError("the dataset has no number columns, and only number columns are read")
    left_out = []
    for c in numbers:
        values = df[c].dropna()
        kind = _infer_kind(values, int(values.nunique()), int(df[c].isna().sum()), c)
        if len(values) and kind in ("id", "constant"):
            left_out.append(c)
    notes = _not_numbers_note(df, numbers)
    if not left_out or len(left_out) == len(numbers):  # none left to use: the data is as it is
        return (*numeric_matrix(df, numbers), notes)
    dropped = set(left_out)
    columns, matrix = numeric_matrix(df, [c for c in numbers if c not in dropped])
    message = (
        f"left out {', '.join(left_out)}: an id or a column of one value says nothing of which "
        "rows are alike; name the columns in 'columns' to use them"
    )
    note = {"message": message, "kind": "columns_left_out", "columns": left_out}
    return columns, matrix, (note, *notes)


def _not_numbers_note(df: pd.DataFrame, numbers: list[str]) -> tuple[dict, ...]:
    """A note naming the columns that are not numbers (the first ``_LISTED_COLUMNS``), which the
    default leaves out: a number written as text would otherwise drop out unseen."""
    read = set(numbers)
    others = [str(c) for c in df.columns if c not in read]
    if not others:
        return ()
    more = len(others) - _LISTED_COLUMNS
    named = ", ".join(others[:_LISTED_COLUMNS]) + (f" and {more} more" if more > 0 else "")
    message = (
        f"only number columns are read, so {named} were not: a number written as text is read "
        "once it is turned into a number column (Calc with number(column))"
    )
    return (
        {
            "message": message,
            "kind": "columns_not_numbers",
            "columns": others[:_LISTED_COLUMNS],
            "more": max(more, 0),
        },
    )


def _fill_gaps(columns: list[str], matrix: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``(matrix with gaps at the column means, the means)``."""
    gaps = np.isnan(matrix)
    empty = gaps.all(axis=0)
    if empty.any():
        raise ModuleError(f"column '{columns[int(empty.argmax())]}' has no values")
    means = np.nanmean(matrix, axis=0)
    return np.where(gaps, means, matrix), means


def _with_columns(df: pd.DataFrame, result: pd.DataFrame, names: list[str]) -> pd.DataFrame:
    """``result`` followed by the columns of ``df`` named in ``output_columns``."""
    if not names:
        return result
    kept = df[pick_columns(df, names)].reset_index(drop=True)
    return pd.concat([result, kept], axis=1)


def _state_arrays(state: dict | None, kind: str, label: str, *keys: str) -> tuple:
    if not isinstance(state, dict) or state.get("type") != kind:
        raise ModuleError(f"the model is not a {label} model")
    try:
        columns = state["columns"]
        arrays = [np.asarray(state[key], dtype=float) for key in keys]
        if not (
            isinstance(columns, list)
            and all(isinstance(c, str) for c in columns)
            and all(a.shape[-1] == len(columns) for a in arrays)
        ):
            raise ValueError
        # one number per column: means of more dimensions would broadcast to a huge matrix
        if any(a.ndim != 1 for key, a in zip(keys, arrays, strict=True) if key == "means"):
            raise ValueError
    except (KeyError, TypeError, ValueError, IndexError, OverflowError):
        raise ModuleError("the model state is damaged") from None
    return columns, *arrays


def _model_matrix(df: pd.DataFrame, columns: list[str], means: np.ndarray) -> np.ndarray:
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ModuleError(f"missing columns: {missing}")
    _, matrix = numeric_matrix(df, columns)
    return np.where(np.isnan(matrix), means, matrix)


# --- k-means ------------------------------------------------------------------------------


NEAREST_CELLS = 2**20  # distances held at once: 1,000 clusters would otherwise take 16 KB a row


def _nearest(scaled: np.ndarray, centers: np.ndarray) -> np.ndarray:
    norms = (centers**2).sum(axis=1)
    rows = max(1, NEAREST_CELLS // len(centers))
    labels = np.empty(len(scaled), dtype=np.intp)
    for start in range(0, len(scaled), rows):
        part = scaled[start : start + rows]
        labels[start : start + rows] = np.argmin(norms - 2.0 * part @ centers.T, axis=1)
    return labels


def _cluster(df: pd.DataFrame, state: dict, output_columns: list[str]) -> pd.DataFrame:
    columns, means, scales, centers = _state_arrays(
        state, "kmeans", "k-means", "means", "scales", "centers"
    )
    scaled = (_model_matrix(df, columns, means) - means) / scales
    labels = _nearest(scaled, centers)
    return _with_columns(df, pd.DataFrame({"cluster": labels}), output_columns)


def kmeans_train(df, params, ctx):
    columns, matrix, notes = _chosen(df, params["columns"])
    filled, means = _fill_gaps(columns, matrix)
    k = params["k"]
    if k > len(df):
        raise ModuleError(f"k={k} is more than the {len(df)} rows")
    if len(np.unique(filled, axis=0)) < k:
        raise ModuleError(f"there are fewer than k={k} distinct rows")
    spread = filled.std(axis=0) if params["standardize"] else np.ones(len(columns))
    scales = np.where(spread > 0, spread, 1.0)
    scaled = (filled - means) / scales
    fit = KMeans(
        n_clusters=k,
        init=params["init"],
        n_init=10,
        max_iter=params["max_iterations"],
        random_state=params["seed"],
    ).fit(scaled)
    state = {
        "type": "kmeans",
        "columns": columns,
        "means": means.tolist(),
        "scales": scales.tolist(),
        "centers": fit.cluster_centers_.tolist(),
    }
    return ModuleOutput(_cluster(df, state, params["output_columns"]), state, notes)


def kmeans_predict(df, params, ctx):
    return ModuleOutput(_cluster(df, ctx.state, params["output_columns"]))


# --- Gaussian mixture -----------------------------------------------------------------------


def _yeo_johnson(x: np.ndarray, lambdas: np.ndarray) -> np.ndarray:
    """The Yeo-Johnson transform of each column of ``x`` with its ``lambdas`` (as sklearn's)."""
    out = np.empty_like(x)
    for j, lam in enumerate(lambdas):
        col, pos = x[:, j], x[:, j] >= 0
        if abs(lam) < 1e-19:
            out[pos, j] = np.log1p(col[pos])
        else:
            out[pos, j] = (np.power(col[pos] + 1, lam) - 1) / lam
        if abs(lam - 2) < 1e-19:
            out[~pos, j] = -np.log1p(-col[~pos])
        else:
            out[~pos, j] = -(np.power(-col[~pos] + 1, 2 - lam) - 1) / (2 - lam)
    return out


def _mixture_space(df: pd.DataFrame, state: dict) -> tuple[list[str], np.ndarray]:
    """The columns and the rows as the mixture sees them: gaps filled, transformed, scaled."""
    columns, means, lambdas, centers, scales = _state_arrays(
        state, "gmm", "Gaussian mixture", "means", "lambdas", "centers", "scales"
    )
    matrix = _model_matrix(df, columns, means)
    if state.get("power_transform"):
        matrix = _yeo_johnson(matrix, lambdas)
    return columns, (matrix - centers) / scales


def _mixture_log_probs(x: np.ndarray, state: dict) -> np.ndarray:
    """Log weight plus log density of each row under each component."""
    try:
        weights = np.asarray(state["weights"], dtype=float)
        mu = np.asarray(state["component_means"], dtype=float)
        chol = np.asarray(state["precisions_cholesky"], dtype=float)
        full = state["covariance"] == "full"
    except (KeyError, TypeError, ValueError):
        raise ModuleError("the model state is damaged") from None
    d = x.shape[1]
    out = np.empty((len(x), len(weights)))
    for k in range(len(weights)):
        if full:
            y = x @ chol[k] - mu[k] @ chol[k]
            log_det = np.log(np.diag(chol[k])).sum()
        else:
            y = (x - mu[k]) * chol[k]
            log_det = np.log(chol[k]).sum()
        out[:, k] = -0.5 * (d * np.log(2 * np.pi) + (y**2).sum(axis=1)) + log_det
    return out + np.log(np.maximum(weights, 1e-300))


def _mixture_clusters(df: pd.DataFrame, state: dict, params: dict) -> pd.DataFrame:
    _, x = _mixture_space(df, state)
    logp = _mixture_log_probs(x, state)
    labels = logp.argmax(axis=1)
    result = {"cluster": labels}
    if params.get("probability"):
        shifted = np.exp(logp - logp.max(axis=1, keepdims=True))
        result["cluster_probability"] = shifted.max(axis=1) / shifted.sum(axis=1)
    return _with_columns(df, pd.DataFrame(result), params["output_columns"])


def gmm_train(df, params, ctx):
    columns, matrix, notes = _chosen(df, params["columns"])
    filled, means = _fill_gaps(columns, matrix)
    k, covariance = params["n_components"], params["covariance"]
    if k > len(df):
        raise ModuleError(f"n_components={k} is more than the {len(df)} rows")
    if covariance == "full" and k * len(columns) ** 2 > MIXTURE_MAX_COVARIANCE:
        raise ModuleError(
            f"a full mixture of {k} components over {len(columns)} columns is too large to keep; "
            "use covariance 'diag', fewer columns or fewer components"
        )
    lambdas = np.zeros(len(columns))
    space = filled
    if params["power_transform"]:
        transform = PowerTransformer(method="yeo-johnson", standardize=False).fit(filled)
        lambdas = transform.lambdas_
        space = _yeo_johnson(filled, lambdas)
    centers = space.mean(axis=0) if params["standardize"] else np.zeros(len(columns))
    spread = space.std(axis=0) if params["standardize"] else np.ones(len(columns))
    scales = np.where(spread > 0, spread, 1.0)
    x = (space - centers) / scales
    rng = np.random.default_rng(params["seed"])
    fit_rows = x if len(x) <= MIXTURE_FIT_ROWS else x[rng.choice(len(x), MIXTURE_FIT_ROWS, False)]
    kind = BayesianGaussianMixture if params["bayesian"] else GaussianMixture
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ConvergenceWarning)  # the fit is as good as it gets
        model = kind(
            n_components=k,
            covariance_type=covariance,
            n_init=params["n_init"],
            max_iter=params["max_iterations"],
            random_state=params["seed"],
        ).fit(fit_rows)
    state = {
        "type": "gmm",
        "columns": columns,
        "means": means.tolist(),
        "power_transform": bool(params["power_transform"]),
        "lambdas": np.asarray(lambdas, dtype=float).tolist(),
        "centers": centers.tolist(),
        "scales": scales.tolist(),
        "covariance": covariance,
        "weights": model.weights_.tolist(),
        "component_means": model.means_.tolist(),
        "precisions_cholesky": model.precisions_cholesky_.tolist(),
    }
    out = _mixture_clusters(df, state, params)
    fit = _mixture_notes(out["cluster"], x, state, len(fit_rows))
    return ModuleOutput(out, state, notes + fit)


def _mixture_notes(labels: pd.Series, x: np.ndarray, state: dict, fitted: int) -> tuple[dict, ...]:
    """The rows in each cluster, and the BIC of the fit (lower is better, comparing runs with
    other n_components on the same columns): what to choose the number of clusters by."""
    k, d = len(state["weights"]), x.shape[1]
    sizes = np.bincount(labels, minlength=k).tolist()
    per_component = d * (d + 1) / 2 if state["covariance"] == "full" else d
    parameters = k * (per_component + d) + k - 1
    loglik = float(np.logaddexp.reduce(_mixture_log_probs(x, state), axis=1).sum())
    bic = -2 * loglik + parameters * np.log(len(x))
    message = (
        f"clusters of {', '.join(f'{n:,}' for n in sizes)} rows; BIC {bic:,.0f} (lower is better "
        "when comparing runs with another n_components on the same columns)"
    )
    if fitted < len(x):
        message += f"; fitted on {fitted:,} of the {len(x):,} rows, all of them assigned"
    return ({"message": message, "kind": "mixture_fit", "sizes": sizes, "bic": float(bic)},)


def gmm_predict(df, params, ctx):
    return ModuleOutput(_mixture_clusters(df, ctx.state, params))


# --- low-rank projection --------------------------------------------------------------------


def nmf_project(matrix: np.ndarray, parts: np.ndarray) -> np.ndarray:
    """The non-negative weights ``w`` minimising ``|matrix - w @ parts|`` (cyclic coordinate
    descent from a fixed start), so the same rows always give the same weights."""
    gram = parts @ parts.T
    target = matrix @ parts.T
    weights = np.maximum(target @ np.linalg.pinv(gram), 0.0)
    for _ in range(_NMF_SWEEPS):
        change = 0.0
        for j in range(len(parts)):
            if gram[j, j] <= 1e-12:
                weights[:, j] = 0.0
                continue
            step = np.maximum(
                weights[:, j] + (target[:, j] - weights @ gram[:, j]) / gram[j, j], 0.0
            )
            change = max(change, float(np.abs(step - weights[:, j]).max(initial=0.0)))
            weights[:, j] = step
        if change <= _NMF_TOLERANCE:
            break
    return weights


def _project(method: str, matrix: np.ndarray, components: np.ndarray) -> np.ndarray:
    return matrix @ components.T if method == "svd" else nmf_project(matrix, components)


def _projection(
    df: pd.DataFrame, state: dict, output_columns: list[str], error: bool = False
) -> pd.DataFrame:
    """The components of each row, and with ``error`` its ``reconstruction_error``: the sum of the
    squared differences between the row's values (a gap at the column's mean) and the values the
    components rebuild, which is large for a row unlike the ones the model learned from."""
    columns, means, components = _state_arrays(state, "lowrank", "low-rank", "means", "components")
    if state.get("method") not in ("svd", "nmf") or components.ndim != 2:
        raise ModuleError("the model state is damaged")
    matrix = _model_matrix(df, columns, means)
    projected = _project(state["method"], matrix, components)
    names = [f"component_{i + 1}" for i in range(len(components))]
    result = pd.DataFrame(projected, columns=names)
    if error:
        result["reconstruction_error"] = ((matrix - projected @ components) ** 2).sum(axis=1)
    return _with_columns(df, result, output_columns)


def lowrank_train(df, params, ctx):
    columns, matrix, notes = _chosen(df, params["columns"])
    filled, means = _fill_gaps(columns, matrix)
    n_components, method = params["n_components"], params["method"]
    limit = min(len(df), len(columns))
    if n_components > limit:
        raise ModuleError(
            f"n_components must be at most {limit} (the smaller of the rows and columns)"
        )
    if method == "nmf":
        negative = [c for c, bad in zip(columns, (filled < 0).any(axis=0), strict=True) if bad]
        if negative:
            raise ModuleError(f"nmf needs values of 0 or more; negative values in {negative}")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ConvergenceWarning)  # the fit is as good as it gets
            model = NMF(
                n_components=n_components, init="nndsvda", max_iter=500, random_state=params["seed"]
            ).fit(filled)
    else:
        model = TruncatedSVD(n_components=n_components, random_state=params["seed"]).fit(filled)
    state = {
        "type": "lowrank",
        "method": method,
        "columns": columns,
        "means": means.tolist(),
        "components": model.components_.tolist(),
    }
    projection = _projection(df, state, params["output_columns"], params["error"])
    return ModuleOutput(projection, state, notes)


def lowrank_predict(df, params, ctx):
    return ModuleOutput(_projection(df, ctx.state, params["output_columns"], params["error"]))


# --- isolation forest ------------------------------------------------------------------------

_TREE_KEYS = ("feature", "threshold", "left", "right", "size")
_MAX_NODES = 200_000  # of all trees together: more would not fit the size limit of a model
_MAX_TREES = 500
_MAX_SAMPLE = 10_000
_MAX_DEPTH = 14  # ceil(log2(_MAX_SAMPLE)): no tree of a fit is deeper


def _path_length(n: np.ndarray) -> np.ndarray:
    """The mean number of splits it takes to single out one of ``n`` points by random splits."""
    n = np.asarray(n, dtype=float)
    out = np.where(n == 2, 1.0, 0.0)
    many = np.maximum(n, 3.0)
    return np.where(n > 2, 2 * (np.log(many - 1) + np.euler_gamma) - 2 * (many - 1) / many, out)


def _tree(tree: dict, width: int) -> tuple[np.ndarray, ...]:
    """A tree of the state as arrays; a child comes after its parent, so a walk always ends."""
    feature, threshold, left, right, size = (np.asarray(tree[key]) for key in _TREE_KEYS)
    # the shapes first: comparing arrays of other shapes would broadcast to a huge one
    if left.ndim != 1 or any(a.shape != left.shape for a in (feature, threshold, right, size)):
        raise ValueError
    nodes = np.arange(len(left))
    inner = left != -1
    if not (
        len(nodes) > 0
        and all(np.issubdtype(a.dtype, np.integer) for a in (feature, left, right, size))
        and ((left > nodes) & (left < len(nodes)))[inner].all()
        and ((right > nodes) & (right < len(nodes)))[inner].all()
        and ((feature >= 0) & (feature < width))[inner].all()
        # one parent each: shared children would be walked once per path to them
        and np.bincount(np.concatenate([left[inner], right[inner]]), minlength=1).max() <= 1
    ):
        raise ValueError
    return feature, threshold.astype(float), left, right, size


def _forest(state: dict, width: int) -> tuple[list[tuple[np.ndarray, ...]], int]:
    """The trees and the sample size of the state, within the limits of a fit."""
    try:
        if not 0 < len(state["trees"]) <= _MAX_TREES:
            raise ValueError
        trees = [_tree(tree, width) for tree in state["trees"]]
        sample = state["sample_size"]
        if not (type(sample) is int and 2 <= sample <= _MAX_SAMPLE):
            raise ValueError
        if sum(len(tree[0]) for tree in trees) > _MAX_NODES:
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ModuleError("the model state is damaged") from None
    return trees, sample


def _path_lengths(x: np.ndarray, tree: tuple[np.ndarray, ...]) -> np.ndarray:
    """The splits that single out each row of ``x`` in ``tree``. The rows go down together, so
    each node reads one column of its own rows."""
    feature, threshold, left, right, size = tree
    leaf = _path_length(size)
    out = np.empty(len(x))
    pending = [(0, 0, np.arange(len(x)))]
    while pending:
        node, depth, rows = pending.pop()
        if not len(rows):
            continue
        if left[node] == -1:
            out[rows] = depth + leaf[node]
        elif depth == _MAX_DEPTH:
            raise ModuleError("the model state is damaged")
        else:
            low = x[rows, feature[node]] <= threshold[node]
            pending.append((left[node], depth + 1, rows[low]))
            pending.append((right[node], depth + 1, rows[~low]))
    return out


def _isolation(df: pd.DataFrame, state: dict, output_columns: list[str]) -> pd.DataFrame:
    """``anomaly_score`` of each row, from 0 to 1: the sooner random splits single a row out,
    the higher; most rows of ordinary data are near 0.5 or below."""
    columns, means = _state_arrays(state, "isolation", "isolation forest", "means")
    trees, sample = _forest(state, len(columns))
    matrix = _model_matrix(df, columns, means)
    x = np.asfortranarray(matrix, dtype=np.float32)  # the trees split single precision
    total = np.zeros(len(x))
    for tree in trees:
        total += _path_lengths(x, tree)
    score = 2.0 ** (-total / (len(trees) * _path_length(sample)))
    return _with_columns(df, pd.DataFrame({"anomaly_score": score}), output_columns)


def isolation_train(df, params, ctx):
    columns, matrix, notes = _chosen(df, params["columns"])
    filled, means = _fill_gaps(columns, matrix)
    if len(df) < 2:
        raise ModuleError("an isolation forest needs at least 2 rows")
    forest = IsolationForest(
        n_estimators=params["n_estimators"],
        max_samples=min(params["sample_size"], len(df)),
        random_state=params["seed"],
    ).fit(filled)
    if sum(e.tree_.node_count for e in forest.estimators_) > _MAX_NODES:
        raise ModuleError("the forest is too large to keep: lower n_estimators or sample_size")
    trees = []
    for estimator, features in zip(forest.estimators_, forest.estimators_features_, strict=True):
        tree = estimator.tree_
        inner = tree.children_left != -1
        trees.append(
            {
                "feature": np.where(inner, features[np.maximum(tree.feature, 0)], -1).tolist(),
                "threshold": tree.threshold.tolist(),
                "left": tree.children_left.tolist(),
                "right": tree.children_right.tolist(),
                "size": tree.n_node_samples.tolist(),
            }
        )
    state = {
        "type": "isolation",
        "columns": columns,
        "means": means.tolist(),
        "sample_size": int(forest.max_samples_),
        "trees": trees,
    }
    return ModuleOutput(_isolation(df, state, params["output_columns"]), state, notes)


def isolation_predict(df, params, ctx):
    return ModuleOutput(_isolation(df, ctx.state, params["output_columns"]))


# --- imputation -----------------------------------------------------------------------------


def _fill(matrix: np.ndarray, state: dict) -> np.ndarray:
    """``matrix`` with its gaps filled by the rule of ``state``: the column's statistic, then for
    "iterative" rounds of each column's regression on the others, within the range seen."""
    gaps = np.isnan(matrix)
    filled = np.where(gaps, state["fill"], matrix)
    for _ in range(state["iterations"]):
        for j in np.flatnonzero(gaps.any(axis=0)):
            rows = gaps[:, j]
            value = state["intercepts"][j] + filled[rows] @ state["coefficients"][j]
            filled[rows, j] = np.clip(value, state["low"][j], state["high"][j])
    return filled


def _fit_regressions(matrix: np.ndarray, state: dict, rounds: int) -> None:
    """Chained ridge regressions: round after round, each column is fitted on the rows that have
    it, from the other columns as filled so far. Sets the coefficients, intercepts and the number
    of rounds of ``state``."""
    gaps = np.isnan(matrix)
    filled = np.where(gaps, state["fill"], matrix)
    d = matrix.shape[1]
    coefficients, intercepts = np.zeros((d, d)), np.zeros(d)
    spread = np.nanstd(matrix, axis=0)
    spread = np.where(spread > 0, spread, 1.0)
    done = 0
    while done < rounds:
        done, moved = done + 1, 0.0
        for j in range(d):
            seen, others = ~gaps[:, j], np.arange(d) != j
            x, y = filled[seen][:, others], matrix[seen, j]
            center, scale = x.mean(axis=0), x.std(axis=0)
            scale = np.where(scale > 0, scale, 1.0)
            z = (x - center) / scale
            gram = z.T @ z + _IMPUTE_RIDGE * np.eye(d - 1)
            weights = np.linalg.solve(gram, z.T @ (y - y.mean())) / scale
            coefficients[j, others] = weights
            intercepts[j] = y.mean() - center @ weights
            missing = ~seen
            if missing.any():
                value = intercepts[j] + filled[missing] @ coefficients[j]
                value = np.clip(value, state["low"][j], state["high"][j])
                moved = max(moved, float(np.abs(value - filled[missing, j]).max() / spread[j]))
                filled[missing, j] = value
        if moved <= _IMPUTE_TOLERANCE:
            break
    state.update(coefficients=coefficients, intercepts=intercepts, iterations=done)


def _imputed(df: pd.DataFrame, state: dict) -> pd.DataFrame:
    columns = state["columns"]
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ModuleError(f"missing columns: {missing}")
    _, matrix = numeric_matrix(df, columns)
    filled = _fill(matrix, state)
    out = df.copy()
    for j, column in enumerate(columns):
        if np.isnan(matrix[:, j]).any():  # a column without a gap keeps its type
            out[column] = filled[:, j]
    return out


def impute_train(df, params, ctx):
    columns, matrix, notes = _chosen(df, params["columns"])
    means = _fill_gaps(columns, matrix)[1]  # refuses a column without a value
    method, d = params["method"], len(columns)
    if method == "iterative" and d > IMPUTE_MAX_COLUMNS:
        raise ModuleError(
            f"iterative imputation takes at most {IMPUTE_MAX_COLUMNS} columns, not {d:,}; "
            "name fewer in 'columns' or use method 'mean' or 'median'"
        )
    state = {
        "type": "impute",
        "columns": columns,
        "fill": np.nanmedian(matrix, axis=0) if method == "median" else means,
        "low": np.nanmin(matrix, axis=0),
        "high": np.nanmax(matrix, axis=0),
        "coefficients": np.zeros((0, d)),  # "iterative" alone: columns x columns
        "intercepts": np.zeros(d),
        "iterations": 0,
    }
    if method == "iterative" and d > 1:
        fit_rows = matrix
        if len(matrix) > IMPUTE_FIT_ROWS:
            rng = np.random.default_rng(params["seed"])
            fit_rows = matrix[rng.choice(len(matrix), IMPUTE_FIT_ROWS, False)]
        empty = np.isnan(fit_rows).all(axis=0)
        if empty.any():
            raise ModuleError(f"column '{columns[int(empty.argmax())]}' has too few values")
        _fit_regressions(fit_rows, state, params["max_iterations"])
    out = _imputed(df, state)
    plain = {k: v.tolist() if isinstance(v, np.ndarray) else v for k, v in state.items()}
    return ModuleOutput(out, plain, notes)


def impute_predict(df, params, ctx):
    keys = ("fill", "low", "high", "intercepts", "coefficients")
    if not isinstance(ctx.state, dict) or ctx.state.get("type") != "impute":
        raise ModuleError("the model is not a missing-value model")
    damaged = ModuleError("the model state is damaged")
    try:
        columns, rounds = ctx.state["columns"], ctx.state["iterations"]
        state = {key: np.asarray(ctx.state[key], dtype=float) for key in keys}
        d = len(columns)
        if not rounds:  # without regressions none are kept
            state["coefficients"] = state["coefficients"].reshape(0, d)
    except (KeyError, TypeError, ValueError):
        raise damaged from None
    shapes = dict.fromkeys(keys, (d,)) | {"coefficients": (d if rounds else 0, d)}
    if not (
        isinstance(columns, list)
        and all(isinstance(c, str) for c in columns)
        and type(rounds) is int
        and 0 <= rounds <= 100
        and all(state[k].shape == shapes[k] and np.isfinite(state[k]).all() for k in keys)
        and (state["low"] <= state["high"]).all()
    ):
        raise damaged
    return ModuleOutput(_imputed(df, {**state, "columns": columns, "iterations": rounds}))


def _train_params(**extra) -> dict:
    return {"columns": _NAMES, "output_columns": _NAMES, "seed": _SEED, **extra}


for module in (
    Module(
        "impute_train",
        "Fill missing numbers (train)",
        "train",
        _schema(
            {
                "columns": _NAMES,
                "method": {
                    "type": "string",
                    "enum": ["iterative", "mean", "median"],
                    "default": "iterative",
                },
                "max_iterations": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                "seed": _SEED,
            }
        ),
        impute_train,
    ),
    Module(
        "impute_predict",
        "Fill missing numbers (apply)",
        "predict",
        _schema({"module_model_id": _MODEL}, ("module_model_id",)),
        impute_predict,
    ),
    Module(
        "kmeans_train",
        "K-means (train)",
        "train",
        _schema(
            _train_params(
                k={"type": "integer", "minimum": 1, "maximum": 1000, "default": 3},
                init={"type": "string", "enum": ["k-means++", "random"], "default": "k-means++"},
                max_iterations={"type": "integer", "minimum": 1, "maximum": 10000, "default": 300},
                standardize={"type": "boolean", "default": True},
            )
        ),
        kmeans_train,
    ),
    Module(
        "kmeans_predict",
        "K-means (assign clusters)",
        "predict",
        _schema({"module_model_id": _MODEL, "output_columns": _NAMES}, ("module_model_id",)),
        kmeans_predict,
    ),
    Module(
        "gmm_train",
        "Gaussian mixture (train)",
        "train",
        _schema(
            _train_params(
                n_components={"type": "integer", "minimum": 1, "maximum": 100, "default": 3},
                covariance={"type": "string", "enum": ["full", "diag"], "default": "full"},
                bayesian={"type": "boolean", "default": False},
                n_init={"type": "integer", "minimum": 1, "maximum": 20, "default": 1},
                max_iterations={"type": "integer", "minimum": 1, "maximum": 10000, "default": 300},
                power_transform={"type": "boolean", "default": False},
                standardize={"type": "boolean", "default": True},
                probability={"type": "boolean", "default": False},
            )
        ),
        gmm_train,
    ),
    Module(
        "gmm_predict",
        "Gaussian mixture (assign clusters)",
        "predict",
        _schema(
            {
                "module_model_id": _MODEL,
                "output_columns": _NAMES,
                "probability": {"type": "boolean", "default": False},
            },
            ("module_model_id",),
        ),
        gmm_predict,
    ),
    Module(
        "lowrank_train",
        "Low-rank projection (train)",
        "train",
        _schema(
            _train_params(
                method={"type": "string", "enum": ["svd", "nmf"], "default": "svd"},
                n_components={"type": "integer", "minimum": 1, "maximum": 1000, "default": 2},
                error={"type": "boolean", "default": False},
            )
        ),
        lowrank_train,
    ),
    Module(
        "lowrank_predict",
        "Low-rank projection (project)",
        "predict",
        _schema(
            {
                "module_model_id": _MODEL,
                "output_columns": _NAMES,
                "error": {"type": "boolean", "default": False},
            },
            ("module_model_id",),
        ),
        lowrank_predict,
    ),
    Module(
        "isolation_train",
        "Isolation forest (train)",
        "train",
        _schema(
            _train_params(
                n_estimators={
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_TREES,
                    "default": 100,
                },
                sample_size={
                    "type": "integer",
                    "minimum": 2,
                    "maximum": _MAX_SAMPLE,
                    "default": 256,
                },
            )
        ),
        isolation_train,
    ),
    Module(
        "isolation_predict",
        "Isolation forest (score)",
        "predict",
        _schema({"module_model_id": _MODEL, "output_columns": _NAMES}, ("module_model_id",)),
        isolation_predict,
    ),
):
    register(module)
