import numpy as np
import pandas as pd
import pytest

from fione.engine.automl import AutoML
from fione.engine.config import ConfigError, TrainConfig


def rows(n: int = 600) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    return pd.DataFrame(
        {
            "a": rng.uniform(-2, 2, n),
            "b": rng.uniform(-2, 2, n),
            "when": pd.Timestamp("2026-01-01") + pd.to_timedelta(rng.integers(0, 700, n), "D"),
        }
    )


def fit(df: pd.DataFrame, **settings):
    config = TrainConfig(target="y", additive=True, max_models=3, nfolds=2, **settings)
    return AutoML(config).fit(df)


def curves(predict, df: pd.DataFrame) -> np.ndarray:
    """The prediction of a few rows along a grid of ``a``: parallel where nothing meets ``a``."""
    grid = np.linspace(-1.5, 1.5, 7)
    return np.array([predict(df.head(5).assign(a=value)) for value in grid]).T


def test_no_two_inputs_meet_in_an_additive_model():
    df = rows()
    df["y"] = np.sin(df["a"]) * df["b"] + df["b"] ** 2 + df["a"]  # they do meet in the truth
    model = fit(df)

    found = curves(lambda frame: model.predict(frame).to_numpy(), df)
    assert np.ptp(found - found[0], axis=1).max() < 1e-6
    assert np.ptp(found[0]) > 0.5  # and ``a`` still acts
    assert {m.spec.name for m in model.members} <= {"LightGBM", "LightGBM_Extra"}


def test_classes_are_additive_in_log_odds():
    df = rows()
    df["y"] = np.where(df["a"] * df["b"] + df["a"] > 0, "yes", "no")
    model = fit(df)
    assert [len(m.models) for m in model.members] == [1]

    def logit(frame):
        p = model.predict_proba(frame)["yes"].to_numpy()
        return np.log(p / (1 - p))

    found = curves(logit, df)
    assert np.ptp(found - found[0], axis=1).max() < 1e-6


def test_a_log_target_stays_additive_under_a_squared_error():
    df = rows()
    noise = np.random.default_rng(1).normal(0, 0.8, len(df))
    df["y"] = 20 * np.exp(df["a"] + df["b"] + noise) + 10  # no prediction is held at 0
    model = fit(df, target_transform="log1p", sort_metric="rmse")

    found = curves(lambda frame: np.log1p(model.predict(frame).to_numpy()), df)
    assert np.ptp(found - found[0], axis=1).max() < 1e-6


@pytest.mark.parametrize(
    "settings",
    [{"algorithms": ["XGBoost"]}, {"exclude_algorithms": ["LightGBM"]}, {"additive": "yes"}],
)
def test_settings_that_leave_no_additive_model_are_refused(settings):
    with pytest.raises(ConfigError):
        TrainConfig(target="y", **{"additive": True} | settings).validate()


def test_a_target_often_0_is_learned_without_a_tweedie_model():
    df = rows()
    spend = np.random.default_rng(2).exponential(5, len(df))
    df["y"] = np.where(df["a"] > 0.5, spend * (df["b"] + 3), 0.0)
    model = fit(df, max_runtime_secs=60)
    assert not [m for m in model.members if "Tweedie" in m.spec.name]

    found = curves(lambda frame: model._predict(frame), df)
    assert np.ptp(found - found[0], axis=1).max() < 1e-6
