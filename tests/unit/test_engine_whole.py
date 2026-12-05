"""A target of whole numbers ranked by the mae is predicted as whole numbers."""

import pickle

import numpy as np
import pandas as pd
import pytest

from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig


def _frame(n: int = 1500, whole: bool = True) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    x = rng.integers(0, 6, n)
    count = x + (rng.random(n) < 0.2)
    return pd.DataFrame(
        {"x": x, "noise": rng.normal(size=n), "count": count if whole else count + 0.25}
    )


def _fit(frame: pd.DataFrame, **config):
    events = []
    config = TrainConfig(
        target="count", task="regression", max_runtime_secs=120, max_models=1, nfolds=3, **config
    )
    model = AutoML(config, events.append, families=["Linear"]).fit(frame)
    notices = [e.data for e in events if e.type == "notice"]
    return model, [n for n in notices if n.get("kind") == "whole_predictions"]


def test_whole_numbers_ranked_by_mae_are_predicted_as_whole_numbers():
    frame = _frame()
    model, said = _fit(frame, sort_metric="mae")
    assert model.whole and said
    predicted = model.predict(frame).to_numpy()
    np.testing.assert_array_equal(predicted, np.round(predicted))
    np.testing.assert_array_equal(predicted, np.round(model._predict(frame)))
    ensemble = model.leaderboard.set_index("model").loc["Ensemble", "cv_score"]
    assert ensemble == pytest.approx(model.metrics["mae"])
    assert model.leaderboard.iloc[0]["cv_score"] == pytest.approx(model.metrics["mae"], rel=0.05)

    loaded = pickle.loads(pickle.dumps(model))
    np.testing.assert_array_equal(loaded.predict(frame).to_numpy(), predicted)


@pytest.mark.parametrize(
    ("whole", "config"),
    [(True, {}), (True, {"sort_metric": "rmse"}), (False, {"sort_metric": "mae"})],
)
def test_other_scores_and_targets_are_not_rounded(whole, config):
    model, said = _fit(_frame(whole=whole), **config)
    assert not model.whole and not said


def test_held_out_predictions_are_judged_as_delivered_with_the_floor_at_0():
    rng = np.random.default_rng(0)
    x = rng.integers(0, 10, 2000)
    count = np.where(x < 8, 0, rng.integers(3, 9, 2000))
    frame = pd.DataFrame({"x": x, "count": count})
    model, said = _fit(
        frame, sort_metric="mae", feature_engineering=False, keep_cv_predictions=True
    )
    assert model.whole and said
    assert model._predict(frame).min() < -0.5  # the line goes below 0 where the counts are 0
    assert model.predict(frame).min() == 0
    assert model.cv_predictions.min() == 0
    assert model.metrics["mae"] == pytest.approx(np.abs(count - model.cv_predictions).mean())
