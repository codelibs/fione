"""Temperature scaling: a classification's probabilities raised to the power ``1 / T`` and
renormalised. ``T`` above 1 pulls them towards equal, below 1 towards certainty. The order of
the classes of a row does not change, so neither does the most probable class.

The temperature is one number for the whole model, fitted on out-of-fold predictions. It is
kept only where it lowers the log loss of rows it was not fitted on by ``MIN_GAIN``. A model
that delivers its probabilities shifted to equal class priors (``sort_metric``
``balanced_logloss``; ``shares`` are the classes' shares) is judged by that log loss: of the
shifted probabilities, every class counting alike.
"""

import numpy as np
from scipy.optimize import minimize_scalar

from fione.engine.metrics import shift_to_equal_priors

LOG_BOUNDS = (np.log(0.2), np.log(5.0))  # of the temperature
MIN_ROWS = 200  # fewer rows cannot tell a gain of MIN_GAIN from chance
MIN_GAIN = 0.01  # of the log loss
_TINY = 1e-15


def apply_temperature(proba: np.ndarray, temperature: float) -> np.ndarray:
    """``proba`` (rows x classes) at ``temperature``; unchanged at 1."""
    if temperature == 1.0 or len(proba) == 0:
        return proba
    scaled = np.log(np.clip(proba, _TINY, None)) / temperature
    scaled -= scaled.max(axis=1, keepdims=True)
    out = np.where(proba > 0, np.exp(scaled), 0.0)  # an impossible class stays impossible
    return out / out.sum(axis=1, keepdims=True)


def log_loss(y: np.ndarray, proba: np.ndarray, shares: np.ndarray | None = None) -> float:
    """The log loss of ``proba``; with ``shares``, the balanced log loss of ``proba`` shifted
    to equal class priors."""
    if shares is not None:
        proba = shift_to_equal_priors(proba, shares)
    losses = -np.log(np.clip(proba[np.arange(len(y)), y], _TINY, 1.0))
    if shares is None:
        return float(losses.mean())
    return float(np.mean([losses[y == k].mean() for k in np.unique(y)]))


def fit_temperature(y: np.ndarray, proba: np.ndarray, shares=None) -> float:
    """The temperature with the lowest log loss of ``proba`` against the class codes ``y``."""
    found = minimize_scalar(
        lambda t: log_loss(y, apply_temperature(proba, float(np.exp(t))), shares),
        bounds=LOG_BOUNDS,
        method="bounded",
    )
    return float(np.exp(found.x))


def cross_fitted(y: np.ndarray, proba: np.ndarray, folds, shares=None) -> np.ndarray:
    """``proba`` with each fold's rows at the temperature fitted on the other folds' rows.
    ``folds``: pairs whose second entry holds a fold's row positions."""
    out = proba.copy()
    for _, valid in folds:
        others = np.ones(len(y), dtype=bool)
        others[valid] = False
        temperature = fit_temperature(y[others], proba[others], shares)
        out[valid] = apply_temperature(proba[valid], temperature)
    return out


def calibrate(y: np.ndarray, proba: np.ndarray, folds, shares=None) -> float:
    """The temperature of the model, fitted on its out-of-fold probabilities ``proba``; 1.0
    where scaling does not help rows it was not fitted on."""
    proba = proba / proba.sum(axis=1, keepdims=True)
    if len(y) < MIN_ROWS or len(folds) < 2:
        return 1.0
    scaled = cross_fitted(y, proba, folds, shares)
    if not log_loss(y, scaled, shares) < (1 - MIN_GAIN) * log_loss(y, proba, shares):
        return 1.0
    return fit_temperature(y, proba, shares)
