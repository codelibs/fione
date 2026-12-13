"""Counts and profit at the thresholds of a binary model's stored ROC curve.

A row is predicted positive when its probability is at least the threshold. The curve's first
point is the one where nothing is predicted positive (its stored threshold, 1, stands for the
infinite one of ``sklearn.metrics.roc_curve``).
"""

from typing import NamedTuple


class Point(NamedTuple):
    threshold: float
    tp: int
    fp: int
    fn: int
    tn: int

    def profit(self, tp: float, fp: float, fn: float, tn: float) -> float:
        """The total value of the rows, given the value of one row of each outcome."""
        return self.tp * tp + self.fp * fp + self.fn * fn + self.tn * tn


def points(
    threshold: list[float], fpr: list[float], tpr: list[float], positives: int, negatives: int
) -> list[Point]:
    """One ``Point`` per point of the curve (thresholds from the highest to the lowest)."""
    out = []
    for at_least, false_rate, true_rate in zip(threshold, fpr, tpr, strict=True):
        tp, fp = round(true_rate * positives), round(false_rate * negatives)
        out.append(Point(at_least, tp, fp, positives - tp, negatives - fp))
    return out


def best(found: list[Point], **values: float) -> int:
    """The index of the most profitable point; on a tie, the one with the highest threshold."""
    return max(range(len(found)), key=lambda i: (found[i].profit(**values), -i))


def at(found: list[Point], asked: float) -> int:
    """The index of the point that stands for the threshold ``asked``: the last one whose
    threshold is not below it (the first, where nothing is positive, when there is none)."""
    return max((i for i in range(1, len(found)) if found[i].threshold >= asked), default=0)
