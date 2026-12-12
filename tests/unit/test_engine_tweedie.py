"""The Tweedie variants of the boosting families: late candidates for a target that is 0 or more
and often exactly 0."""

import json

import joblib
import numpy as np
import pandas as pd
import pytest

from fione.engine import explain
from fione.engine.automl import LATE_ORDER, TWEEDIE_ORDER, TWEEDIE_WEIGHTS, AutoML
from fione.engine.config import ConfigError, Deadline, NoModelError, TrainConfig
from fione.engine.families import FAMILIES


def _claims(n=600, seed=0, zero=0.7):
    """An amount that is exactly 0 in about ``zero`` of the rows and skewed in the others."""
    rng = np.random.default_rng(seed)
    a, b = rng.normal(size=n), rng.normal(size=n)
    amount = rng.gamma(2.0, 50.0 * np.exp(0.6 * a), n)
    y = np.where(rng.uniform(size=n) < zero, 0.0, amount)
    return pd.DataFrame({"a": a, "b": b, "y": y})


def _searched(monkeypatch, df, families=None, **config):
    """The families a fit would search, without searching them."""
    seen = []

    def spy(self, names, *args, **kwargs):
        seen.append(names)
        raise NoModelError("stopped")

    monkeypatch.setattr(AutoML, "_search", spy)
    config.setdefault("target", "y")
    with pytest.raises(NoModelError):
        AutoML(TrainConfig(max_runtime_secs=600, **config), families=families).fit(df)
    return seen[0]


def test_the_tweedie_variants_are_late_candidates_of_a_target_with_many_zeros(monkeypatch):
    names = _searched(monkeypatch, _claims())
    assert [n for n in names if n in TWEEDIE_ORDER] == list(TWEEDIE_ORDER)
    assert set(TWEEDIE_ORDER) <= set(LATE_ORDER)
    assert set(TWEEDIE_WEIGHTS) == set(TWEEDIE_ORDER)


@pytest.mark.parametrize(
    "df, config",
    [
        (_claims(zero=0.05), {}),  # few zeros
        (_claims().assign(y=lambda d: d["y"] - 1.0), {}),  # negative values
        (_claims(), {"sort_metric": "mae"}),  # the median suits an absolute error
        (_claims(), {"quantile": 0.5}),
        (_claims(), {"target_transform": "log1p"}),
        (_claims().assign(y=lambda d: (d["y"] > 0).astype(int)), {"task": "classification"}),
    ],
)
def test_the_tweedie_variants_are_not_searched_otherwise(monkeypatch, df, config):
    assert not set(_searched(monkeypatch, df, **config)) & set(TWEEDIE_ORDER)


def test_the_chosen_algorithms_cover_their_tweedie_variants(monkeypatch):
    names = _searched(monkeypatch, _claims(), algorithms=["LightGBM"])
    assert [n for n in names if n in TWEEDIE_ORDER] == ["LightGBM_Tweedie"]


def test_the_tweedie_variants_leave_linear_spline_its_time():
    order = list(LATE_ORDER)
    assert max(map(order.index, TWEEDIE_ORDER)) < order.index("LinearSpline")


@pytest.mark.parametrize(
    "others",
    [("LinearBoost", "LinearOpen", "LinearSpline"), ("LinearBoost",), ("LinearValues",)],
)
def test_the_tweedie_variants_take_a_quarter_of_the_late_time(monkeypatch, others):
    from test_engine_late import _schedule

    late = (*TWEEDIE_ORDER, *others)
    calls = _schedule(monkeypatch, reference_secs=1e-6, late=late)
    shares = {name: share for name, share, _ in calls}
    # Nothing is used, so 100 s are left: a quarter is 25 s, half of it the first one's.
    assert shares["LightGBM_Tweedie"] == pytest.approx(100 / 8, rel=0.01)


def test_a_named_tweedie_variant_is_not_compared_with_log1p():
    events = []
    config = TrainConfig(target="y", target_transform="auto", max_models=1, max_runtime_secs=600)
    model = AutoML(config, events.append, families=["LightGBM", "LightGBM_Tweedie"]).fit(_claims())
    assert model.config.target_transform == "none"
    assert not [e for e in events if e.data.get("kind") == "target_transform_error"]


def test_naming_a_tweedie_variant_for_a_target_with_negative_values_is_refused():
    df = _claims().assign(y=lambda d: d["y"] - 1.0)
    config = TrainConfig(target="y", max_runtime_secs=600)
    with pytest.raises(ConfigError, match="LightGBM_Tweedie"):
        AutoML(config, families=["LightGBM_Tweedie"]).fit(df)


@pytest.mark.parametrize("name", TWEEDIE_ORDER)
def test_a_tweedie_variant_predicts_a_mean_of_0_or_more(name):
    df = _claims()
    X, y = df[["a", "b"]], df["y"].to_numpy()
    spec = FAMILIES[name]("regression", 0)
    model = spec.fit(spec.defaults, X[:400], y[:400], X[400:], y[400:], Deadline(60))
    pred = spec.predict(model, X[400:])
    assert pred.min() >= 0
    assert 0.3 * y.mean() < pred.mean() < 3 * y.mean()


def _objective(name, model):
    """The loss the fitted booster says it learned."""
    if name == "LightGBM_Tweedie":
        return model.booster_.params["objective"]
    if name == "XGBoost_Tweedie":
        return json.loads(model.get_booster().save_config())["learner"]["objective"]["name"]
    return model.get_all_params()["loss_function"]


@pytest.mark.parametrize("name", TWEEDIE_ORDER)
def test_a_tweedie_variant_learns_with_the_tweedie_loss(name):
    df = _claims(300)
    X, y = df[["a", "b"]], df["y"].to_numpy()
    spec = FAMILIES[name]("regression", 0)
    model = spec.fit(spec.defaults, X[:200], y[:200], X[200:], y[200:], Deadline(60))
    assert "tweedie" in _objective(name, model).lower()


def test_contributions_of_a_model_with_tweedie_members_add_up_to_its_prediction(tmp_path):
    df = _claims()
    model = AutoML(
        TrainConfig(target="y", max_models=6, max_runtime_secs=600),
        families=list(TWEEDIE_ORDER),
    ).fit(df)
    assert model.members and {m.spec.name for m in model.members} <= set(TWEEDIE_ORDER)
    rows = df.drop(columns="y").head(50)
    found = explain.contributions(model, rows)
    total = found.values.sum(axis=(1, 2)) + found.bias.sum(axis=1)
    assert np.allclose(total, model.predict(rows), rtol=1e-4, atol=1e-4)
    joblib.dump(model, tmp_path / "model.joblib")
    # a file this test wrote itself a line above, so loading it runs no foreign code
    loaded = joblib.load(tmp_path / "model.joblib")
    assert np.allclose(loaded.predict(df), model.predict(df))
