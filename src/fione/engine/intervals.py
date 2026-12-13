"""The range of a regression prediction: split conformal on the out-of-fold predictions.

A new row that is like the validated rows (exchangeable with them) has its value within
``half_width`` of its prediction with a probability of about ``RANGE_PERCENT``; the width is
the same for every row.
"""

import numpy as np

RANGE_PERCENT = 90


def _rank(n: int) -> int:
    """The finite-sample conformal rank among ``n`` residuals, ``ceil((n + 1) * 0.9)``."""
    return ((n + 1) * RANGE_PERCENT + 99) // 100


def half_width(
    truth: np.ndarray, predicted: np.ndarray, groups: np.ndarray | None = None
) -> float | None:
    """The ``_rank``-th smallest ``|truth - predicted|``; ``None`` when an error is not finite or
    the rank does not exist: with fewer than 9 rows, or fewer than 9 ``groups`` (one label per
    row) when the entries of a group (related rows, or the copies of one row) are not
    independent."""
    errors = np.sort(np.abs(truth - predicted))
    independent = len(errors) if groups is None else len(np.unique(groups))
    if _rank(independent) > independent or not np.isfinite(errors).all():
        return None
    return float(errors[_rank(len(errors)) - 1])
