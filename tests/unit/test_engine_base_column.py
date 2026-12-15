"""base_column: the models learn the target minus a numeric column, which is added back."""

import pickle

import numpy as np
import pandas as pd
import pytest

from fione.engine import explain
from fione.engine.automl import AutoML
from fione.engine.config import ConfigError, TrainConfig
from fione.predict import batch


def _prices(n=600, seed=0):
    """A price that stays near the last price, whose spread is far wider than the step."""
    rng = np.random.default_rng(seed)
    last = rng.normal(100.0, 20.0, n)
    signal = rng.normal(size=n)
    return pd.DataFrame(
        {"last": last, "signal": signal, "price": last + signal + rng.normal(scale=0.1, size=n)}
    )


def _config(**over):
    return TrainConfig(
        target="price",
        base_column="last",
        max_runtime_secs=60,
        max_models=3,
        nfolds=3,
        keep_cv_predictions=True,
        **over,
    )


@pytest.fixture(scope="module")
def fitted():
    events = []
    return AutoML(_config(), events.append).fit(_prices()), events


def test_the_column_is_added_back_to_every_prediction(fitted):
    model, _ = fitted
    # far past every price of the training rows, where the trees alone could not follow
    rows = pd.DataFrame({"last": [1000.0, 100.0], "signal": [1.0, -1.0]})
    assert model.predict(rows).to_numpy() == pytest.approx([1001.0, 99.0], abs=0.5)


def test_scores_and_kept_predictions_are_of_the_target(fitted):
    model, _ = fitted
    price = _prices()["price"].to_numpy()
    assert model.cv_predictions == pytest.approx(price, abs=1.5)
    assert model.metrics["rmse"] == pytest.approx(
        np.sqrt(np.mean((model.cv_predictions - price) ** 2))
    )
    assert model.metrics["r2"] > 0.99  # of the price, not of the step
    board = model.leaderboard.set_index("model")
    assert board.loc["Ensemble", "cv_score"] == pytest.approx(model.metrics["rmse"])


def test_the_run_says_what_the_models_learn(fitted):
    _, events = fitted
    kinds = [e.data.get("kind") for e in events if e.type == "notice"]
    assert "base_column" in kinds
    finished = next(e for e in events if e.type == "finished")
    assert finished.data["metrics"]["r2"] > 0.99


@pytest.mark.parametrize("bad", [None, "abc", float("inf")])
def test_a_row_without_a_number_in_the_column_is_refused(fitted, bad):
    model, _ = fitted
    with pytest.raises(ConfigError, match="'last'"):
        model.predict(pd.DataFrame({"last": [100.0, bad], "signal": [0.0, 0.0]}))


def test_batch_prediction_says_which_column_a_row_lacks(fitted):
    model, _ = fitted
    rows = pd.DataFrame({"last": [100.0, np.nan], "signal": [0.0, 0.0]})
    with pytest.raises(batch.PredictInputError, match="base_column 'last'"):
        batch.batch_predict(model, rows, [])


def test_contributions_add_up_to_the_prediction(fitted):
    model, _ = fitted
    rows = pd.DataFrame({"last": [150.0, 60.0], "signal": [0.0, 0.0]})
    found = explain.contributions(model, rows)
    assert found.prediction[:, 0] == pytest.approx(model.predict(rows).to_numpy(), abs=1e-6)
    at = found.columns.index("last")
    assert found.values[0, 0, at] - found.values[1, 0, at] == pytest.approx(90.0, abs=2.0)


@pytest.mark.parametrize("column", ["last", "signal"])
def test_partial_dependence_runs_on_a_model_with_a_base_column(fitted, column):
    model, _ = fitted
    rows = _prices(80)
    rows.loc[0, "last"] = np.nan  # a row the model cannot predict is left out
    found = explain.partial_dependence(model, rows, column)
    assert np.isfinite(found.average).all()


def test_the_model_survives_pickling(fitted):
    model, _ = fitted
    rows = _prices(20)
    again = pickle.loads(pickle.dumps(model))
    assert again.predict(rows).to_numpy() == pytest.approx(model.predict(rows).to_numpy())


@pytest.mark.parametrize(
    "over",
    [
        {"base_column": "price"},
        {"base_column": ""},
        {"ignored_columns": ["last"]},
        {"task": "classification"},
        {"target_transform": "log1p"},
        {"sort_metric": "r2"},
        {"stopping_metric": "mape"},
        {"event_column": "signal"},
    ],
)
def test_options_the_column_cannot_go_with(over):
    with pytest.raises(ConfigError):
        TrainConfig(**{"target": "price", "base_column": "last", **over}).validate()


@pytest.mark.parametrize(
    "change, says",
    [
        (lambda df: df.drop(columns=["last"]), "not in the data"),
        (lambda df: df.assign(last=df["last"].astype(str) + "x"), "number"),
        (lambda df: df.assign(last=df["last"].where(df.index > 2)), "without one: 3"),
        (lambda df: df.assign(price=df["price"].astype(str) + "x"), "number"),
        (lambda df: df.assign(last=100.0), "not an input"),
    ],
)
def test_data_the_column_cannot_be_used_on(change, says):
    with pytest.raises(ConfigError, match=says):
        AutoML(_config(), lambda e: None).fit(change(_prices(100)))


def test_a_base_column_the_models_do_not_read_is_refused():
    """A time column is no input of its own where another column carries its trend."""
    t = np.arange(300) + 0.5
    df = pd.DataFrame({"t": t, "day": 2 * t + 1, "x": np.random.default_rng(0).normal(size=300)})
    df["y"] = df["t"] + df["x"]
    config = TrainConfig(
        target="y", base_column="t", time_column="t", max_runtime_secs=30, max_models=1, nfolds=3
    )
    with pytest.raises(ConfigError, match="not an input"):
        AutoML(config, lambda e: None).fit(df)


def test_whole_numbers_are_a_regression_and_extra_rows_learn_the_same_step():
    df = _prices(200).round().astype({"price": int, "last": int})
    extra = _prices(100, seed=1).round().astype({"price": int, "last": int})
    config = TrainConfig(
        target="price", base_column="last", max_runtime_secs=30, max_models=1, nfolds=3
    )
    model = AutoML(config, lambda e: None).fit(df, extra=extra)
    assert model.task == "regression"
    rows = pd.DataFrame({"last": [500], "signal": [0.0]})
    assert model.predict(rows).iloc[0] == pytest.approx(500.0, abs=1.5)
