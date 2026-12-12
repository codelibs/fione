"""Temperature scaling of a classification's probabilities, kept only where it lowers the log
loss of rows it was not fitted on."""

import numpy as np
import pandas as pd
import pytest

from fione.engine import automl as automl_module
from fione.engine import explain
from fione.engine.automl import AutoML
from fione.engine.calibration import (
    apply_temperature,
    calibrate,
    cross_fitted,
    fit_temperature,
    log_loss,
)
from fione.engine.config import ConfigError, TrainConfig
from fione.engine.metrics import shift_to_equal_priors


def _logloss(y, proba):
    return float(-np.log(np.clip(proba[np.arange(len(y)), y], 1e-15, 1)).mean())


def _overconfident(n=4_000, classes=3, sharpen=3.0, seed=0):
    """Labels drawn from ``truth``; the probabilities given are sharper than the truth."""
    rng = np.random.default_rng(seed)
    truth = rng.dirichlet(np.ones(classes) * 2, n)
    y = np.array([rng.choice(classes, p=p) for p in truth])
    given = truth**sharpen
    return y, given / given.sum(axis=1, keepdims=True), truth


def test_a_temperature_undoes_overconfidence():
    y, given, truth = _overconfident()
    temperature = fit_temperature(y, given)
    assert temperature == pytest.approx(3.0, rel=0.15)
    assert _logloss(y, apply_temperature(given, temperature)) < _logloss(y, given)


def test_a_temperature_keeps_the_most_probable_class_and_sums_to_1():
    _, given, _ = _overconfident()
    out = apply_temperature(given, 2.5)
    assert np.array_equal(out.argmax(axis=1), given.argmax(axis=1))
    assert np.allclose(out.sum(axis=1), 1)
    assert np.array_equal(apply_temperature(given, 1.0), given)
    certain = np.array([[1.0, 0.0], [0.0, 1.0]])
    assert np.allclose(apply_temperature(certain, 4.0), certain, atol=1e-3)


def test_a_class_with_no_probability_keeps_none():
    out = apply_temperature(np.array([[0.0, 0.2, 0.8]]), 0.2)
    assert out[0, 0] == 0.0 and out.sum() == pytest.approx(1.0)


def test_each_fold_is_calibrated_by_the_other_folds():
    y, given, _ = _overconfident()
    folds = [(None, part) for part in np.array_split(np.arange(len(y)), 4)]
    out = cross_fitted(y, given, folds)
    train = np.concatenate([part for _, part in folds[1:]])
    expected = apply_temperature(given[folds[0][1]], fit_temperature(y[train], given[train]))
    assert np.allclose(out[folds[0][1]], expected)


def test_probabilities_delivered_at_equal_priors_are_judged_by_the_balanced_log_loss():
    y, given, _ = _overconfident()
    keep = (y == 0) | (np.random.default_rng(1).uniform(size=len(y)) < 0.1)
    y, given = y[keep], given[keep]
    shares = np.bincount(y) / len(y)
    folds = [(None, part) for part in np.array_split(np.arange(len(y)), 4)]
    temperature = calibrate(y, given, folds, shares)
    out = apply_temperature(given, temperature)
    assert temperature != 1.0
    assert log_loss(y, out, shares) < log_loss(y, given, shares)


def _noisy(n=1_500, seed=0):
    """A table whose boosted probabilities are far from the truth: small and noisy."""
    rng = np.random.default_rng(seed)
    X = pd.DataFrame({f"x{i}": rng.normal(size=n) for i in range(8)})
    y = (rng.uniform(size=n) < 1 / (1 + np.exp(-0.7 * X["x0"]))).astype(int)
    return X.assign(y=y)


@pytest.mark.parametrize("weight", [None, "w"])
def test_fit_stores_a_temperature_only_where_it_helps_and_predicts_with_it(weight):
    df = _noisy()
    if weight:  # the scores, and so the gate, count a row as often as its weight
        df = df.assign(w=np.where(df["x0"] > 0, 3.0, 1.0))
    events = []
    settings = {"target": "y", "weight_column": weight, "max_models": 1, "max_runtime_secs": 600}
    model = AutoML(TrainConfig(**settings), events.append, families=["RandomForest"]).fit(df)
    plain = AutoML(
        TrainConfig(**settings, calibrate_probabilities=False), families=["RandomForest"]
    ).fit(df)
    assert plain.temperature == 1.0
    X = df.drop(columns="y")
    expected = apply_temperature(plain.predict_proba(X).to_numpy(), model.temperature)
    assert np.allclose(model.predict_proba(X).to_numpy(), expected, atol=1e-6)
    said = [e.data for e in events if e.type == "notice" and e.data.get("kind") == "calibrated"]
    assert (model.temperature != 1.0) == bool(said)
    if model.temperature != 1.0:
        assert model.metrics["logloss"] < plain.metrics["logloss"]


def test_a_model_pickled_before_calibration_existed_predicts_as_it_did():
    model = AutoML(
        TrainConfig(target="y", max_models=1, max_runtime_secs=600, calibrate_probabilities=False),
        families=["Linear"],
    ).fit(_noisy(300))
    model.__dict__.pop("temperature", None)
    assert model.temperature == 1.0


def test_contributions_of_a_calibrated_model_add_up_to_its_probabilities():
    df = _noisy()
    config = TrainConfig(target="y", max_models=2, max_runtime_secs=600)
    model = AutoML(config, families=["LightGBM", "Linear"]).fit(df)
    model.temperature = 2.0  # whatever the gate chose
    rows = df.drop(columns="y").head(40)
    found = explain.contributions(model, rows)
    total = found.values.sum(axis=2) + found.bias
    assert np.allclose(total[:, 0], model.predict_proba(rows).to_numpy()[:, 1], atol=1e-6)
    assert np.allclose(found.prediction, total)


@pytest.mark.parametrize("sort_metric", ["auto", "balanced_logloss"])
def test_contributions_of_a_calibrated_multiclass_model_add_up(sort_metric):
    rng = np.random.default_rng(0)
    X = pd.DataFrame({f"x{i}": rng.normal(size=900) for i in range(4)})
    cut = X["x0"] + rng.normal(size=900)
    df = X.assign(y=np.where(cut > 1.2, "c", np.where(cut > 0.3, "b", "a")))
    config = TrainConfig(target="y", sort_metric=sort_metric, max_models=2, max_runtime_secs=600)
    model = AutoML(config, families=["LightGBM", "Linear"]).fit(df)
    model.temperature = 2.0  # whatever the gate chose
    rows = X.head(40)
    found = explain.contributions(model, rows)
    total = found.values.sum(axis=2) + found.bias
    if (
        sort_metric == "balanced_logloss"
    ):  # delivered shifted to equal class priors, after the temperature
        total = shift_to_equal_priors(total, model.proba_shift)
    assert np.allclose(total, model.predict_proba(rows).to_numpy(), atol=1e-6)


@pytest.mark.parametrize("config", [{"time_column": "when"}, {"decision": "balanced"}])
def test_it_is_not_tried_where_it_would_look_ahead_or_move_labels_unjudged(monkeypatch, config):
    def refuse(*args):
        raise AssertionError("calibrate was called")

    monkeypatch.setattr(automl_module, "calibrate", refuse)
    df = _noisy(600).assign(when=pd.date_range("2024-01-01", periods=600, freq="h"))
    AutoML(
        TrainConfig(target="y", max_models=1, max_runtime_secs=600, **config), families=["Linear"]
    ).fit(df)


def test_calibrate_probabilities_is_checked():
    with pytest.raises(ConfigError, match="calibrate_probabilities"):
        TrainConfig(target="y", calibrate_probabilities="yes").validate()
