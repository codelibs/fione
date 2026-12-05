"""A log1p model ranked by a squared error predicts the mean: a factor on expm1(prediction)."""

import pickle

import numpy as np
import pandas as pd
import pytest

from fione.engine import explain
from fione.engine.automl import AutoML, _mean_factor
from fione.engine.config import TrainConfig


def _frame(n: int = 1500) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    x, other = rng.normal(size=n), rng.normal(size=n)
    price = np.exp(6 + 0.5 * x + rng.normal(size=n))
    return pd.DataFrame({"x": x, "other": other, "price": price})


def _fit(**config):
    events = []
    config = TrainConfig(target="price", max_runtime_secs=120, max_models=1, nfolds=3, **config)
    model = AutoML(config, events.append, families=["Linear"]).fit(_frame())
    notices = [e.data for e in events if e.type == "notice"]
    return model, [n for n in notices if n.get("kind") == "log_target_scale"]


def test_the_factor_is_fitted_where_predictions_are_low_and_not_where_they_are_right():
    y = np.array([1.0, 4.0, 2.0, 8.0, 3.0, 6.0])
    folds = [np.array([0, 1]), np.array([2, 3]), np.array([4, 5])]
    assert _mean_factor(y, y / 2, folds) == pytest.approx(2.0)
    assert _mean_factor(y, y.copy(), folds) is None
    assert _mean_factor(y, np.zeros_like(y), folds) is None


def test_a_log_target_asked_to_rank_by_rmse_delivers_scaled_predictions():
    model, said = _fit(target_transform="log1p", sort_metric="rmse")
    frame = _frame()
    assert model.target_scale > 1.2  # the mean of a log-normal is far above its median
    assert said[0]["factor"] == model.target_scale
    raw = np.expm1(model._predict(frame))
    predicted = model.predict(frame).to_numpy()
    np.testing.assert_allclose(predicted, raw * model.target_scale)
    plain = np.sqrt(np.mean((frame["price"] - raw) ** 2))
    assert np.sqrt(np.mean((frame["price"] - predicted) ** 2)) < plain
    ensemble = model.leaderboard.set_index("model").loc["Ensemble", "cv_score"]
    assert ensemble == pytest.approx(model.metrics["rmse"])
    single = model.leaderboard.iloc[0]["cv_score"]
    assert single == pytest.approx(model.metrics["rmse"], rel=0.01)

    found = explain.contributions(model, frame.head(20))
    np.testing.assert_allclose(found.values.sum(-1) + found.bias, found.prediction)
    np.testing.assert_allclose(found.prediction[:, 0], predicted[:20])

    loaded = pickle.loads(pickle.dumps(model))
    np.testing.assert_allclose(loaded.predict(frame).to_numpy(), predicted)


@pytest.mark.parametrize(
    "config",
    [
        {"target_transform": "log1p"},  # sort_metric "auto", as the proposal leaves it
        {"target_transform": "log1p", "sort_metric": "rmsle"},
        {"target_transform": "log1p", "sort_metric": "mae"},
        {"target_transform": "none"},
    ],
)
def test_other_scores_and_targets_keep_their_predictions(config):
    model, said = _fit(**config)
    assert model.target_scale is None and not said
