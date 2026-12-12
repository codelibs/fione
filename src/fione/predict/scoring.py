"""Scores of a prediction of data that holds the answers."""

import numpy as np
import pandas as pd

from fione.engine import metrics
from fione.engine.model import TrainedModel
from fione.engine.search import row_copies
from fione.predict.batch import prediction_columns

# they rank one class against another or average over the classes
_NEED_TWO_CLASSES = frozenset(
    "auc gini aucpr lift_top_group balanced_accuracy mean_per_class_error balanced_logloss "
    "f1 macro_f1 precision recall mcc kappa qwk".split()
)


def labelled_scores(
    model: TrainedModel,
    truth: pd.Series,
    predicted: pd.DataFrame,
    weight: pd.Series | None = None,
) -> dict | None:
    """How good ``predicted`` (the ``prediction_columns`` of ``model``) is against ``truth``, the
    target column of the rows predicted: ``rows`` compared, ``rows_left_out`` (no value, a label
    the model does not know, not a number) and ``metrics``, weighted by ``weight`` (the model's
    weight column, when the data holds it). ``not_comparable`` names the metrics that the
    cross-validation measured in another way. None with no row to compare, and for a model of
    the time until an event."""
    if model.config.event_column is not None:
        return None
    if model.classes_ is None:
        if truth.dtype.kind in "mM":  # dates are not the numbers that were learned
            return None
        y = pd.to_numeric(truth, errors="coerce").to_numpy("float64", na_value=np.nan)
        pred = predicted["predict"].to_numpy("float64")
        known = np.isfinite(y)
        prior = None  # the predictions are final: the cut points of a rating are applied
    else:
        values = truth.astype(object).where(truth.notna(), None)
        y = pd.Index(model.classes_).get_indexer(values)
        pred = predicted[prediction_columns(model)[1:]].to_numpy("float64")
        known = y >= 0
        prior = model.class_prior
    rows = int(known.sum())
    if not rows:
        return None
    y_known, pred_known = y[known], pred[known]
    weighted = False
    if weight is not None:
        w = pd.to_numeric(weight, errors="coerce").to_numpy("float64", na_value=np.nan)[known]
        if np.isfinite(w).all() and (w >= 0).all() and w.sum() > 0:
            taken = np.repeat(np.arange(rows), row_copies(w))
            y_known, pred_known, weighted = y_known[taken], pred_known[taken], True
    found = metrics.summary(model.task, y_known, pred_known, prior, model.config.quantile)
    one_class = model.classes_ is not None and len(np.unique(y_known)) < 2
    values = {
        name: float(v)
        for name, v in found.items()
        if np.isfinite(v) and not (one_class and name in _NEED_TWO_CLASSES)
    }
    if model.config.weight_column is not None and not weighted:
        other = list(values)
    elif model.classes_ is None and isinstance(model.class_prior, metrics.Cuts):
        # the cross-validation scored the numbers before the cut points gave them a rating
        other = [name for name in values if name != "rounded_qwk"]
    else:
        other = []
    return {
        "rows": rows,
        "rows_left_out": len(known) - rows,
        "metrics": values,
        "not_comparable": other,
    }
