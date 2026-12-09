"""Metrics for sorting the leaderboard, stopping a search early and reporting (spec 5.4).

Classification predictions are class probabilities of shape (n, k) for labels 0..k-1;
regression predictions are values of shape (n,). Every metric is one entry of ``REGISTRY``.
A metric that counts right answers (accuracy, F1, kappa, ...) uses the class ``choose`` picks.
The models are trained on log loss or squared error whatever the metric, except that a relative
error (``RELATIVE_ERRORS``) weights each row by ``relative_weight``: the metric ranks the
models, stops the search and is reported.
"""

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from scipy.special import xlogy
from scipy.stats import rankdata, skew
from sklearn.metrics import average_precision_score, matthews_corrcoef, roc_auc_score

from fione.engine.config import ConfigError
from fione.engine.prep import Task
from fione.engine.search import Folds, pinball, score
from fione.engine.survival import concordance

TOP_K = 3  # the k of top3_accuracy and map3
TOP_SHARE = 0.10  # the share of rows lift_top_group looks at
MAX_RATING_RANGE = 1000  # rounded_qwk needs a confusion matrix of range x range
CLASS_AUC_LIMIT = (
    20  # a target of up to this many classes also gets the AUC of each (``auc[<class>]``)
)


@dataclass(frozen=True)
class Metric:
    name: str
    task: Task
    higher_is_better: bool
    compute: Callable[[np.ndarray, np.ndarray, np.ndarray | None], float]
    # whether the metric is defined for the target ``y`` (class codes or values) of ``classes``
    # classes (0 for regression)
    applies: Callable[[np.ndarray, int], bool] = lambda y, classes: True
    # reported only for two classes (ranking measures; they are still allowed to sort by)
    binary_summary: bool = False
    why: str = ""  # said when ``applies`` is false
    # ``compute`` takes the configured quantile where the other metrics take the prior
    quantile: bool = False
    # ``y`` is the time and the event flag in two columns (an ``event_column``), and the metric
    # is defined only for them
    survival: bool = False


class Cuts(np.ndarray):
    """The decision of a tuned ordinal target: ``k - 1`` increasing cut points on the expected
    class (the probabilities times the class numbers); a row is the class its expected value
    falls in. It is given to ``choose`` where a prior would be. For a regression of ratings
    (``rounded_qwk``) it holds the lowest rating first, then the cut points on the prediction."""


def choose(pred: np.ndarray, prior: np.ndarray | None = None) -> np.ndarray:
    """The class index per row: the largest probability, or with ``prior`` (the classes'
    shares of the training data, or ``(1 - t, t)`` for the threshold t of a tuned decision) the
    largest probability relative to its weight, or with ``Cuts`` the class that the expected
    class number falls in."""
    if isinstance(prior, Cuts):
        return np.searchsorted(np.asarray(prior), pred @ np.arange(pred.shape[1]))
    return (pred if prior is None else pred / prior).argmax(axis=1)


# --- classification ------------------------------------------------------------------------


def _auc(y, pred, prior):
    if pred.shape[1] == 2:
        return float(roc_auc_score(y, pred[:, 1]))
    labels = np.arange(pred.shape[1])
    return float(roc_auc_score(y, pred, multi_class="ovr", average="macro", labels=labels))


def _one_vs_rest(y, pred, measure) -> float:
    """``measure(is_class, score)`` for the second class of two, or its mean over the classes
    that occur in ``y`` (the others have no positive row)."""
    if pred.shape[1] == 2:
        return float(measure(y == 1, pred[:, 1]))
    present = [c for c in range(pred.shape[1]) if (y == c).any()]
    return float(np.mean([measure(y == c, pred[:, c]) for c in present]))


def _average_precision(y, pred, prior):
    return _one_vs_rest(y, pred, average_precision_score)


def _gini(y, pred, prior):
    return 2.0 * _auc(y, pred, prior) - 1.0


def _lift(is_class: np.ndarray, scores: np.ndarray) -> float:
    base = float(np.mean(is_class))
    if base == 0.0:
        return float("nan")
    cut = max(1, int(np.ceil(TOP_SHARE * len(scores))))
    edge = np.sort(scores)[::-1][cut - 1]
    above, tied = scores > edge, scores == edge
    # The rows tied at the edge share the places left, so the row order does not matter.
    found = float(is_class[above].sum()) + float(is_class[tied].mean()) * (cut - above.sum())
    return found / cut / base


def _lift_top_group(y, pred, prior):
    return _one_vs_rest(y, pred, _lift)


def _accuracy(y, pred, prior):
    return float(np.mean(choose(pred, prior) == y))


def _confusion(y: np.ndarray, picked: np.ndarray, k: int) -> np.ndarray:
    """Counts with the true class in the rows and the picked class in the columns."""
    return np.bincount(y * k + picked, minlength=k * k).reshape(k, k)


def _recalls(table: np.ndarray) -> np.ndarray:
    return np.diag(table) / np.maximum(table.sum(axis=1), 1)


def _balanced_accuracy(y, pred, prior):
    table = _confusion(y, choose(pred, prior), pred.shape[1])
    return float(np.mean(_recalls(table)[table.sum(axis=1) > 0]))


def _misclassification(y, pred, prior):
    return 1.0 - _accuracy(y, pred, prior)


def _mean_per_class_error(y, pred, prior):
    return 1.0 - _balanced_accuracy(y, pred, prior)


def _precision_recall_f1(y, pred, prior) -> tuple[float, float, float]:
    """Of the second class for two classes, else the mean over the classes that occur in the
    answers or the predictions (a class neither has is left out; a zero count gives 0)."""
    k = pred.shape[1]
    table = _confusion(y, choose(pred, prior), k)
    hit, said, truth = np.diag(table), table.sum(axis=0), table.sum(axis=1)
    precision = hit / np.maximum(said, 1)
    recall = hit / np.maximum(truth, 1)
    f1 = 2 * hit / np.maximum(said + truth, 1)
    if k == 2:
        return float(precision[1]), float(recall[1]), float(f1[1])
    seen = (said + truth) > 0
    return float(precision[seen].mean()), float(recall[seen].mean()), float(f1[seen].mean())


def _precision(y, pred, prior):
    return _precision_recall_f1(y, pred, prior)[0]


def _recall(y, pred, prior):
    return _precision_recall_f1(y, pred, prior)[1]


def _f1(y, pred, prior):
    return _precision_recall_f1(y, pred, prior)[2]


def _macro_f1(y, pred, prior):
    """The mean of the F1 of every class that occurs in the answers or the predictions: for two
    classes both of them (``f1`` is the second class's alone)."""
    table = _confusion(y, choose(pred, prior), pred.shape[1])
    said, truth = table.sum(axis=0), table.sum(axis=1)
    f1 = 2 * np.diag(table) / np.maximum(said + truth, 1)
    return float(f1[(said + truth) > 0].mean())


def _mcc(y, pred, prior):
    return float(matthews_corrcoef(y, choose(pred, prior)))


def _kappa_of(table: np.ndarray, quadratic: bool) -> float:
    """Cohen's kappa of a confusion matrix, with the squared distance of the classes as the
    weight when ``quadratic`` (the classes are in their order)."""
    k = len(table)
    seen = table / table.sum()
    expected = np.outer(seen.sum(axis=1), seen.sum(axis=0))
    if quadratic:
        steps = np.arange(k)
        weight = (steps[:, None] - steps[None, :]) ** 2
    else:
        weight = 1.0 - np.eye(k)
    worst = float(np.sum(weight * expected))
    return 1.0 - float(np.sum(weight * seen)) / worst if worst > 0 else float("nan")


def _kappa(y, pred, prior):
    return _kappa_of(_confusion(y, choose(pred, prior), pred.shape[1]), quadratic=False)


def _qwk(y, pred, prior):
    return _kappa_of(_confusion(y, choose(pred, prior), pred.shape[1]), quadratic=True)


def shift_to_equal_priors(pred: np.ndarray, shares: np.ndarray) -> np.ndarray:
    """``pred`` with each class's probability divided by the class's share of the training data
    and the rows renormalised: the probabilities as they would be if every class were as common
    as the others. A class with no share keeps its probability."""
    shifted = pred / np.where(shares > 0, shares, 1.0)
    return shifted / shifted.sum(axis=1, keepdims=True)


def _balanced_logloss(y, pred, prior):
    """The mean over the classes of each class's mean log loss: the log loss of a task whose
    classes count alike, however rare one is. A class that does not occur in ``y`` is left
    out. (A model ranked by it delivers probabilities shifted to equal class priors, which are
    what this is computed on.)"""
    picked = np.clip(pred[np.arange(len(y)), y], 1e-15, 1.0)
    losses = -np.log(picked)
    return float(np.mean([losses[y == k].mean() for k in range(pred.shape[1]) if (y == k).any()]))


def _brier(y, pred, prior):
    """The mean squared distance of the probabilities from the answer: for two classes the
    usual squared error of the second class's probability, for more the sum over the classes."""
    if pred.shape[1] == 2:
        return float(np.mean((pred[:, 1] - y) ** 2))
    own = pred[np.arange(len(y)), y]
    return float(np.mean(np.sum(pred**2, axis=1) - 2 * own + 1))


def _rank_of_answer(y, pred) -> np.ndarray:
    """How many classes the model thinks at least as likely as the true one (a tie counts
    against the model, so a model that cannot tell the classes apart gets no credit)."""
    return np.sum(pred >= pred[np.arange(len(y)), y][:, None], axis=1) - 1


def _top_k_accuracy(y, pred, prior):
    return float(np.mean(_rank_of_answer(y, pred) < TOP_K))


def _map_at_k(y, pred, prior):
    rank = _rank_of_answer(y, pred)
    return float(np.mean(np.where(rank < TOP_K, 1.0 / (rank + 1), 0.0)))


# --- regression ----------------------------------------------------------------------------


def _non_negative(y, classes) -> bool:
    return bool((y >= 0).all())


def _rmse(y, pred, prior):
    return score("regression", y, pred)


def _mse(y, pred, prior):
    return float(np.mean((y - pred) ** 2))


def _mae(y, pred, prior):
    return float(np.mean(np.abs(y - pred)))


def _medae(y, pred, prior):
    return float(np.median(np.abs(y - pred)))


def _r2(y, pred, prior):
    total = float(np.sum((y - np.mean(y)) ** 2))
    return 1.0 - float(np.sum((y - pred) ** 2)) / total if total > 0 else 0.0


def _explained_variance(y, pred, prior):
    total = float(np.var(y))
    return 1.0 - float(np.var(y - pred)) / total if total > 0 else 0.0


def _rmsle(y, pred, prior):
    return float(np.sqrt(np.mean((np.log1p(y) - np.log1p(np.maximum(pred, 0.0))) ** 2)))


def _mape(y, pred, prior):
    return float(np.mean(np.abs(y - pred) / np.abs(y)))


def _rmspe(y, pred, prior):
    return float(np.sqrt(np.mean(((y - pred) / y) ** 2)))


def _smape(y, pred, prior):
    size = np.abs(y) + np.abs(pred)
    return float(
        np.mean(np.divide(2 * np.abs(y - pred), size, out=np.zeros_like(size), where=size > 0))
    )


def _correlation(a: np.ndarray, b: np.ndarray) -> float:
    a, b = a - a.mean(), b - b.mean()
    norm = float(np.sqrt(np.sum(a * a) * np.sum(b * b)))
    return float(np.sum(a * b)) / norm if norm > 0 else float("nan")


def _pearson(y, pred, prior):
    return _correlation(y, pred)


def _spearman(y, pred, prior):
    return _correlation(rankdata(y), rankdata(pred))


def _gini_of(answer: np.ndarray, pred: np.ndarray) -> float:
    """Rows with the same prediction share their answers' mean, so their order does not
    matter."""
    _, group = np.unique(-pred, return_inverse=True)
    mean = np.bincount(group, weights=answer) / np.bincount(group)
    ordered = mean[group][np.argsort(group, kind="stable")]
    n = len(ordered)
    return float(np.cumsum(ordered).sum() / ordered.sum() - (n + 1) / 2) / n


def _normalized_gini(y, pred, prior):
    return _gini_of(y, pred) / _gini_of(y, y)


def _gini_applies(y, classes) -> bool:
    return bool((y >= 0).all()) and float(y.sum()) > 0 and _gini_of(y, y) > 0


def _poisson(y, pred, prior):
    pred = np.maximum(pred, 1e-9)
    return float(2.0 * np.mean(xlogy(y, y / pred) - (y - pred)))


def _whole_ratings(y, classes) -> bool:
    return bool(np.all(y == np.round(y))) and 1 <= y.max() - y.min() < MAX_RATING_RANGE


def _rounded_qwk(y, pred, prior):
    low, high = int(y.min()), int(y.max())
    if isinstance(prior, Cuts):  # fitted cut points; the lowest rating comes first
        picked = int(prior[0]) + np.searchsorted(np.asarray(prior[1:]), pred)
    else:
        picked = np.round(pred)
    picked = np.clip(picked, low, high).astype(int) - low
    return _kappa_of(_confusion(y.astype(int) - low, picked, high - low + 1), quadratic=True)


def _metrics() -> dict[str, Metric]:
    """The default metric of a task comes first: ``auto`` means it."""
    c, r = "classification", "regression"
    over = lambda y, classes: classes > TOP_K  # noqa: E731
    from_k = lambda y, classes: classes >= TOP_K  # noqa: E731
    found = [
        Metric("logloss", c, False, lambda y, p, _: score(c, y, p)),
        Metric("auc", c, True, _auc, binary_summary=True),
        Metric("accuracy", c, True, _accuracy),
        Metric("aucpr", c, True, _average_precision, binary_summary=True),
        Metric("gini", c, True, _gini, binary_summary=True),
        Metric("lift_top_group", c, True, _lift_top_group, binary_summary=True),
        Metric("balanced_accuracy", c, True, _balanced_accuracy),
        Metric("misclassification", c, False, _misclassification),
        Metric("mean_per_class_error", c, False, _mean_per_class_error),
        Metric("f1", c, True, _f1),
        Metric("macro_f1", c, True, _macro_f1),
        Metric("precision", c, True, _precision),
        Metric("recall", c, True, _recall),
        Metric("mcc", c, True, _mcc),
        Metric("kappa", c, True, _kappa),
        Metric("qwk", c, True, _qwk),
        Metric("brier", c, False, _brier),
        Metric("balanced_logloss", c, False, _balanced_logloss),
        Metric("top3_accuracy", c, True, _top_k_accuracy, over, why=f"needs over {TOP_K} classes"),
        Metric("map3", c, True, _map_at_k, from_k, why=f"needs {TOP_K} classes or more"),
        Metric("rmse", r, False, _rmse),
        Metric("mae", r, False, _mae),
        Metric("r2", r, True, _r2),
        Metric("mse", r, False, _mse),
        Metric("rmsle", r, False, _rmsle, _non_negative, why="needs target values of 0 or more"),
        Metric(
            "mape",
            r,
            False,
            _mape,
            lambda y, k: bool((y != 0).all()),
            why="needs target values other than 0",
        ),
        Metric(
            "rmspe",
            r,
            False,
            _rmspe,
            lambda y, k: bool((y != 0).all()),
            why="needs target values other than 0",
        ),
        Metric("smape", r, False, _smape),
        Metric("medae", r, False, _medae),
        Metric("explained_variance", r, True, _explained_variance),
        Metric("pearson", r, True, _pearson),
        Metric("spearman", r, True, _spearman),
        Metric(
            "normalized_gini",
            r,
            True,
            _normalized_gini,
            _gini_applies,
            why="needs target values of 0 or more",
        ),
        Metric(
            "poisson", r, False, _poisson, _non_negative, why="needs target values of 0 or more"
        ),
        Metric("pinball", r, False, lambda y, p, quantile: pinball(y, p, quantile), quantile=True),
        Metric(
            "concordance", r, True, lambda y, p, _: concordance(y[:, 0], y[:, 1], p), survival=True
        ),
        Metric(
            "rounded_qwk",
            r,
            True,
            _rounded_qwk,
            _whole_ratings,
            why="needs whole-number target values",
        ),
    ]
    return {m.name: m for m in found}


REGISTRY = _metrics()
ALLOWED: dict[str, tuple[str, ...]] = {
    task: tuple(m.name for m in REGISTRY.values() if m.task == task)
    for task in ("classification", "regression")
}
HIGHER_IS_BETTER = frozenset(m.name for m in REGISTRY.values() if m.higher_is_better)
# What the rating and the model page read; they are always reported.
CORE = frozenset({"logloss", "auc", "accuracy", "rmse", "mae", "r2"})


def automatic(task: Task, quantile: float | None = None, survival: bool = False) -> str:
    """What ``auto`` means: log loss, RMSE or, for a ``quantile``, the pinball loss or, with an
    ``event_column`` (``survival``), the concordance."""
    if survival:
        return "concordance"
    return "pinball" if quantile is not None else ALLOWED[task][0]


def resolve(
    name: str, task: Task, field: str, quantile: float | None = None, survival: bool = False
) -> str:
    """The metric ``name`` means; ConfigError if it does not apply. With an ``event_column``
    (``survival``) only the concordance does: the others compare a prediction with the time."""
    name = name.lower()
    if name == "auto":
        return automatic(task, quantile, survival)
    if name not in ALLOWED[task]:
        raise ConfigError(
            f"{field} {name!r} does not apply to {task}; use auto or one of {list(ALLOWED[task])}"
        )
    if REGISTRY[name].quantile and quantile is None:
        raise ConfigError(f"{field} {name!r} needs a quantile")
    if REGISTRY[name].survival != survival:
        raise ConfigError(
            f"{field} {name!r} needs an event_column"
            if survival is False
            else f"{field} must be auto or concordance with an event_column, not {name!r}"
        )
    return name


def check(name: str, y: np.ndarray, classes: int, field: str) -> None:
    """ConfigError if the metric is not defined for this target (``y``: class codes, or the
    values in the target's own units; ``classes``: 0 for regression)."""
    metric = REGISTRY[name]
    if not metric.applies(y, classes):
        raise ConfigError(f"{field} {name!r} {metric.why}")


def value(
    name: str,
    y: np.ndarray,
    pred: np.ndarray,
    prior: np.ndarray | None = None,
    quantile: float | None = None,
) -> float:
    if name not in REGISTRY:
        raise ValueError(f"unknown metric {name!r}")
    metric = REGISTRY[name]
    with np.errstate(all="ignore"):
        return metric.compute(y, pred, quantile if metric.quantile else prior)


# The relative errors, with the power of the target that scales a row's squared error to its share
# of the metric: a row weighs 1 / |y| ** power. Their weights are capped at this quantile so that
# a few targets close to 0 do not decide the fit.
RELATIVE_ERRORS = {"mape": 1, "rmspe": 2}
# The regression metrics that measure an error in the target's own units, as it is given: a model
# that learns log1p(y) is still ranked on them in those units.
ORIGINAL_UNITS = frozenset({"rmse", "mse", "mae", "medae", "r2", "explained_variance"})
# The relative or logarithmic errors that nothing weights: the models learn the target as it is
# with squared error unless it is given as log1p (``RELATIVE_ERRORS`` are weighted instead).
UNWEIGHTED_RELATIVE = frozenset({"smape", "rmsle"})
# The correlations: they do not depend on the scale of the predictions, so they rank the models
# that learn the target as it is as well as an error in its own units does.
CORRELATIONS = frozenset({"pearson", "spearman"})
# A non-negative target skewed more than this may be learned better as log1p (see the tip in
# ``fione.tools.builtin`` for the evidence behind the value).
TARGET_SKEW = 1.0
# ... and when the ranking metric is RMSLE, the error the logarithm measures: on every regression
# set measured with RMSLE that skewed 0.5 or more, the logarithm helped or held.
RMSLE_TARGET_SKEW = 0.5
# The logarithm has to cut the skewness at least by half for the advice to log1p to stand: a
# target that is already a logarithm, or mostly 0, stays as skewed.
TARGET_SKEW_CUT = 0.5
RELATIVE_WEIGHT_CAP = 0.99
# The regression metrics that rank by the squared error in the target's own units.
SQUARED_ERRORS = frozenset({"rmse", "mse", "r2"})
# The regression metrics whose best average of predictions is not the one of squared error: the
# blend is chosen on them (the relative errors also weight the rows, see above). The others are
# squared error or a correlation, which the average of well-fitted models serves as well, or
# (rounded_qwk) are decided after the blend.
BLEND_ON_METRIC = frozenset(
    {"pinball", "mae", "medae", "smape", "rmsle", "poisson", *RELATIVE_ERRORS}
)


def skew_limit(sort_metric: str) -> float:
    """The skewness above which a target is skewed enough for log1p when ranked by this metric."""
    return RMSLE_TARGET_SKEW if sort_metric == "rmsle" else TARGET_SKEW


def log1p_skew(y: np.ndarray, limit: float = TARGET_SKEW) -> float | None:
    """The skewness of a target of 0 or more that is skewed above ``limit`` and that log1p
    brings down to ``TARGET_SKEW_CUT`` of it or less, else ``None``."""
    if len(y) <= 2 or y.min() < 0:
        return None
    skewness = float(skew(y, bias=False))
    if not skewness > limit:
        return None
    return skewness if float(skew(np.log1p(y), bias=False)) <= TARGET_SKEW_CUT * skewness else None


def relative_weight(y: np.ndarray, name: str, log1p: bool = False) -> np.ndarray:
    """Row weights of mean 1 that make squared error count as the relative error ``name`` does;
    with ``log1p`` the error is on log1p(y), which already shrinks it by 1 + y."""
    weight = 1.0 / np.abs(y) ** RELATIVE_ERRORS[name]
    if log1p:
        weight *= (1.0 + y) ** RELATIVE_ERRORS[name]
    weight = np.minimum(weight, np.quantile(weight, RELATIVE_WEIGHT_CAP))
    return weight / weight.mean()


# The metrics a decision can be tuned for. Precision and recall are left out: either one is
# best served by predicting almost nothing or almost everything.
TUNABLE = frozenset(
    {
        "accuracy",
        "misclassification",
        "balanced_accuracy",
        "mean_per_class_error",
        "f1",
        "macro_f1",
        "mcc",
        "kappa",
        "qwk",
    }
)


MAX_ORDINAL_CLASSES = 50  # the most classes whose cut points are fitted (qwk)


def check_tuned(sort_metric: str, classes: int) -> None:
    """ConfigError unless ``decision="tuned"`` can be fitted: two classes, or for ``qwk`` more
    (their order is the order of the labels; at most ``MAX_ORDINAL_CLASSES``), and a ranking
    metric from ``TUNABLE`` (``sort_metric`` resolved)."""
    if classes != 2 and not (sort_metric == "qwk" and classes <= MAX_ORDINAL_CLASSES):
        raise ConfigError(
            "decision 'tuned' needs a target with two classes, or sort_metric 'qwk' for up to "
            f"{MAX_ORDINAL_CLASSES} ordered ones"
        )
    if sort_metric not in TUNABLE:
        raise ConfigError(
            f"decision 'tuned' needs a sort_metric that counts right answers "
            f"({sorted(TUNABLE)}), got {sort_metric!r}"
        )


def check_cost(classes: int) -> None:
    """ConfigError unless ``decision="cost"`` can be fitted: the costs are those of the second
    class missed and of the first class flagged as the second, so there are two classes."""
    if classes != 2:
        raise ConfigError("decision 'cost' needs a target with two classes")


def _from_counts(name: str, tp, fp, fn, tn) -> np.ndarray:
    """The metric of the 2x2 tables (arrays of counts; the second class is the positive one)."""
    n = tp + fp + fn + tn
    with np.errstate(all="ignore"):
        if name in ("accuracy", "misclassification"):
            right = (tp + tn) / n
            return right if name == "accuracy" else 1.0 - right
        if name in ("balanced_accuracy", "mean_per_class_error"):
            recalls = [tp / (tp + fn), tn / (tn + fp)]
            present = [r for r in recalls if np.isfinite(r).all()]  # a class with no rows
            mean = sum(present) / len(present)
            return mean if name == "balanced_accuracy" else 1.0 - mean
        if name == "f1":
            return np.where(2 * tp + fp + fn > 0, 2 * tp / (2 * tp + fp + fn), 0.0)
        if name == "macro_f1":
            second = np.where(2 * tp + fp + fn > 0, 2 * tp / (2 * tp + fp + fn), 0.0)
            first = np.where(2 * tn + fp + fn > 0, 2 * tn / (2 * tn + fp + fn), 0.0)
            return (first + second) / 2.0
        if name == "mcc":
            root = np.sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
            return np.where(root > 0, (tp * tn - fp * fn) / root, 0.0)
        # kappa, and qwk, which is the same for two classes
        right = (tp + tn) / n
        chance = ((tp + fp) * (tp + fn) + (tn + fn) * (tn + fp)) / n**2
        return np.where(chance < 1.0, (right - chance) / (1.0 - chance), np.nan)


def tune_cuts(y: np.ndarray, pred: np.ndarray) -> Cuts:
    """The cut points on the expected class that give the best quadratic weighted kappa of the
    answers ``y`` (class numbers): each cut in turn moves over a grid between its neighbours,
    a few passes from the middles between the class numbers. The rows are sorted by expected
    class once and the answers counted up to each place, so that a confusion table is read off
    the counts at the cut points, whatever the number of rows."""
    return _fit_cuts(y, pred @ np.arange(pred.shape[1]), pred.shape[1])


def tune_rating_cuts(y: np.ndarray, pred: np.ndarray) -> Cuts:
    """The cut points on a regression ``pred`` of whole ratings ``y`` that give the best quadratic
    weighted kappa (``tune_cuts`` with the rating as the expected class), after the lowest
    rating."""
    low = int(y.min())
    cuts = _fit_cuts(y.astype(int) - low, pred - low, int(y.max()) - low + 1)
    return np.concatenate([[low], np.asarray(cuts) + low]).view(Cuts)


def _fit_cuts(y: np.ndarray, expected: np.ndarray, k: int) -> Cuts:
    """``tune_cuts`` for the expected class numbers of ``k`` classes."""
    n = len(y)
    order = np.argsort(expected, kind="stable")
    ranked = expected[order]
    counts = np.zeros((k, n + 1), dtype=np.int64)  # counts[c, i]: answers c among the i lowest
    for c in range(k):
        counts[c, 1:] = np.cumsum(y[order] == c)
    cuts = np.arange(k - 1) + 0.5

    def kappa(at):
        # a row is the class of the first cut it does not pass: rows up to a cut are below it
        edges = np.concatenate([[0], np.searchsorted(ranked, at, side="right"), [n]])
        return _kappa_of(counts[:, edges[1:]] - counts[:, edges[:-1]], quadratic=True)

    best = kappa(cuts)
    best = -np.inf if not np.isfinite(best) else best
    for _ in range(3):
        before = best
        for i in range(k - 1):
            low = cuts[i - 1] if i else -0.5
            high = cuts[i + 1] if i < k - 2 else k - 0.5
            for at in np.linspace(low, high, 41)[1:-1]:
                trial = cuts.copy()
                trial[i] = at
                value = kappa(trial)
                if np.isfinite(value) and value > best + 1e-12:
                    best, cuts = value, trial
        if best <= before:
            break
    return cuts.view(Cuts)


def tune_prior(name: str, y: np.ndarray, pred: np.ndarray) -> np.ndarray:
    """The ``prior`` (two classes) under which ``choose`` picks the second class exactly when its
    probability is above the threshold that serves the metric ``name`` best on ``pred``:
    ``(1 - t, t)`` does it, as ``p1 / t > p0 / (1 - t)`` is ``p1 > t``. The thresholds tried
    are the midpoints between neighbouring probabilities (so no row sits on the threshold),
    all judged from one sort. Of equal values the one nearest to 0.5 wins. For ``qwk`` with more
    than two classes it is the ``Cuts`` of ``tune_cuts``."""
    if pred.ndim == 1:  # a regression of ratings (rounded_qwk)
        return tune_rating_cuts(y, pred)
    if pred.shape[1] > 2:
        return tune_cuts(y, pred)
    sign = 1.0 if name in HIGHER_IS_BETTER else -1.0
    return _best_threshold(
        y, pred[:, 1], lambda tp, fp, fn, tn: sign * _from_counts(name, tp, fp, fn, tn)
    )


def tune_cost(y: np.ndarray, pred: np.ndarray, miss: float, false_alarm: float) -> np.ndarray:
    """The ``prior`` (two classes, as ``tune_prior`` gives it) of the threshold with the lowest
    cost on ``pred``: ``miss`` for each row of the second class given the first, ``false_alarm``
    for each row of the first class given the second."""
    return _best_threshold(y, pred[:, 1], lambda tp, fp, fn, tn: -(miss * fn + false_alarm * fp))


def _best_threshold(y: np.ndarray, p1: np.ndarray, score) -> np.ndarray:
    """``(1 - t, t)`` for the threshold t that gives the largest ``score(tp, fp, fn, tn)`` (counts
    of the second class as the positive one; non-finite values are not chosen) when the second
    class is predicted for a probability ``p1`` above it. The thresholds tried are the midpoints
    between neighbouring probabilities (so no row sits on the threshold), all judged from one
    sort. Of equal values the one nearest to 0.5 wins."""
    order = np.argsort(-p1, kind="stable")
    ranked, positive = p1[order], (y[order] == 1)
    cut = np.append(np.flatnonzero(np.diff(ranked) != 0), len(ranked) - 1)  # last row of a value
    values = ranked[cut]  # the distinct probabilities, largest first
    # Candidate k predicts the second class for the k largest distinct probabilities (0..all).
    tp = np.concatenate([[0.0], np.cumsum(positive)[cut]])
    fp = np.concatenate([[0.0], cut + 1.0]) - tp
    total = float(positive.sum())
    scored = score(tp, fp, total - tp, (len(y) - total) - fp)
    t = (np.concatenate([[1.0], values]) + np.concatenate([values, [0.0]])) / 2.0
    t = np.clip(t, 1e-6, 1 - 1e-6)
    # a candidate the clipped threshold does not give (none flagged above a probability of 1, all
    # flagged below a probability of 0) is not one: ``choose`` would flag other rows than counted
    flagged = len(values) - np.searchsorted(values[::-1], t, side="right")
    scored = np.where(np.isfinite(scored) & (flagged == np.arange(len(t))), scored, -np.inf)
    best = np.flatnonzero(scored == scored.max())
    t = float(t[best[np.argmin(np.abs(t[best] - 0.5))]])
    return np.array([1.0 - t, t])


def cost_per_row(
    y: np.ndarray, pred: np.ndarray, prior: np.ndarray | None, miss: float, false_alarm: float
) -> float:
    """The mean cost of the classes ``choose`` gives for ``pred`` under ``prior``."""
    chosen = choose(pred, prior)
    missed = float(((y == 1) & (chosen == 0)).sum())
    alarms = float(((y == 0) & (chosen == 1)).sum())
    return (miss * missed + false_alarm * alarms) / len(y)


def loss(
    name: str,
    y: np.ndarray,
    pred: np.ndarray,
    prior: np.ndarray | None = None,
    quantile: float | None = None,
) -> float:
    """``value`` oriented so that lower is better; an undefined value is the worst."""
    v = value(name, y, pred, prior, quantile)
    if not np.isfinite(v):
        return float("inf")
    return -v if name in HIGHER_IS_BETTER else v


def fold_std(
    name: str,
    y: np.ndarray,
    pred: np.ndarray,
    folds: Folds,
    prior: np.ndarray | None = None,
    quantile: float | None = None,
) -> float:
    """Standard deviation of the metric over the validation folds, leaving out the folds where
    it is undefined (an AUC of a part with one class); NaN if there is none."""
    values = np.array([value(name, y[valid], pred[valid], prior, quantile) for _, valid in folds])
    values = values[np.isfinite(values)]
    return float(np.std(values)) if len(values) else float("nan")


def summary(
    task: Task,
    y: np.ndarray,
    pred: np.ndarray,
    prior: np.ndarray | None = None,
    quantile: float | None = None,
    labels=None,
) -> dict[str, float]:
    """Every metric of the task that is defined for the data, in the target's own units.
    The ranking measures (AUC, ...) only for two classes; for up to ``CLASS_AUC_LIMIT`` classes
    named by ``labels``, each also gets its AUC against the other classes (``auc[<label>]``, for
    a class with a row in ``y`` and a row of another class). Besides the core metrics, a value
    that is not a number is left out. The pinball loss is reported only for a ``quantile``, and the
    concordance, which alone is, only for ``y`` of a time and an event flag."""
    classes = pred.shape[1] if task == "classification" else 0
    out = {}
    for name in ALLOWED[task]:
        metric = REGISTRY[name]
        if metric.survival != (y.ndim == 2):  # the time and the event flag in two columns
            continue
        if not metric.applies(y, classes) or metric.binary_summary and classes != 2:
            continue
        if metric.quantile and quantile is None:
            continue
        try:
            v = value(name, y, pred, prior, quantile)
        except MemoryError:  # a table over many classes: report what fits
            if name in CORE:
                raise
            continue
        if name in CORE or np.isfinite(v):
            out[name] = v
    if labels is not None and 2 < classes <= CLASS_AUC_LIMIT and y.ndim == 1:
        for code, label in enumerate(labels):
            is_class = y == code
            if is_class.any() and not is_class.all():
                out[f"auc[{label}]"] = float(roc_auc_score(is_class, pred[:, code]))
    return out
