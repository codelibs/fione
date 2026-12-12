from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from fione.engine import metrics as engine_metrics
from fione.predict.scoring import labelled_scores


def stub(**fields):
    """What ``labelled_scores`` reads of a model."""
    config = SimpleNamespace(
        event_column=None, quantile=None, weight_column=fields.pop("weight_column", None)
    )
    made = {"classes_": None, "class_prior": None, "task": "regression", "config": config}
    return SimpleNamespace(**(made | fields))


def test_scores_are_weighted_by_the_weight_column_of_the_data():
    model = stub(weight_column="w")
    truth = pd.Series([1.0, 2.0, 3.0])
    predicted = pd.DataFrame({"predict": [1.0, 2.0, 5.0]})

    plain = labelled_scores(model, truth, predicted)
    weighted = labelled_scores(model, truth, predicted, pd.Series([0, 0, 3]))

    assert plain["metrics"]["mae"] == pytest.approx(2 / 3)
    assert weighted["metrics"]["mae"] == pytest.approx(2.0)
    assert weighted["rows"] == 3 and weighted["not_comparable"] == []
    assert plain["not_comparable"] == list(plain["metrics"])


def test_one_class_gives_no_score_that_needs_both():
    model = stub(classes_=["no", "yes"], task="classification")
    predicted = pd.DataFrame({"predict": ["no"] * 3, "p_no": [0.9] * 3, "p_yes": [0.1] * 3})

    scores = labelled_scores(model, pd.Series(["no"] * 3), predicted)

    assert scores["metrics"]["accuracy"] == 1.0
    assert not {"auc", "aucpr", "f1", "mcc", "precision", "recall"} & set(scores["metrics"])


def test_a_rating_is_compared_with_cross_validation_by_its_kappa_only():
    model = stub(class_prior=np.array([1, 1.5, 2.5]).view(engine_metrics.Cuts))
    truth = pd.Series([1.0, 2.0, 3.0])

    scores = labelled_scores(model, truth, pd.DataFrame({"predict": [1.0, 2.0, 3.0]}))

    assert "rounded_qwk" not in scores["not_comparable"]
    assert "rmse" in scores["not_comparable"]


def test_dates_are_not_scored_as_numbers():
    truth = pd.Series(pd.to_datetime(["2026-01-01", "2026-01-02"]))
    predicted = pd.DataFrame({"predict": [1.0, 2.0]})
    assert labelled_scores(stub(), truth, predicted) is None
