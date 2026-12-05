"""LinearValues: small trees boosted from a linear model with a column for every repeated value."""

import pickle

import numpy as np
import pandas as pd
import pytest

from fione.engine import automl as automl_module
from fione.engine import explain
from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.engine.families import FAMILIES
from fione.engine.model import Member, TrainedModel, feature_importance
from fione.engine.prep import VALUE_ROWS, Prep
from fione.engine.search import Deadline


def _data(n=6000, seed=0, kind="regression"):
    """A target that follows the exact value of ``hours`` (80 values, an effect of each its own,
    in no order), beside a number all its own, a few-valued number and a category."""
    rng = np.random.default_rng(seed)
    hours = rng.integers(0, 80, n) / 10
    effect = np.random.default_rng(1).normal(scale=2.0, size=80)
    df = pd.DataFrame(
        {
            "hours": hours,
            "own": rng.normal(size=n),
            "few": rng.integers(0, 3, n).astype(float),
            "kind": rng.choice(list("xyz"), n),
        }
    )
    score = effect[np.round(hours * 10).astype(int)] + df["own"] + 0.5 * df["few"]
    if kind == "regression":
        df["y"] = score + rng.normal(scale=0.3, size=n)
    elif kind == "multiclass":
        df["y"] = pd.cut(score + rng.logistic(size=n), [-np.inf, -1, 1, np.inf], labels=False)
    else:
        df["y"] = (score + rng.logistic(scale=0.5, size=n) > 0).astype(int)
    return df


def test_the_view_is_the_linear_view_and_the_values_beside_it():
    X = _data().drop(columns="y")
    prep = Prep().fit(X)
    assert set(prep._value_at.values()) == {"hours"}  # not the number of its own values
    assert "few" in prep._level_at.values()  # a few whole numbers are levels already
    linear, view = prep.linear(X), prep.values(X)
    np.testing.assert_array_equal(view[linear.columns].to_numpy(), linear.to_numpy())
    added = list(view.columns[linear.shape[1] :])
    assert added == [*prep._level_at, *prep._value_at]
    name = next(iter(prep._value_at))
    np.testing.assert_array_equal(view[name].to_numpy(), X["hours"].to_numpy())
    assert prep.value_width == prep.level_width + X["hours"].nunique()


def test_a_number_needs_rows_for_each_of_its_values():
    n = VALUE_ROWS * 100
    X = pd.DataFrame({"a": np.arange(n) % 100 / 7, "b": np.arange(n) % 101 / 7})
    assert list(Prep().fit(X)._value_at.values()) == ["a"]


def test_a_date_written_as_a_number_is_not_read_by_its_values():
    days = pd.date_range("2025-01-01", periods=100).strftime("%Y%m%d").astype(int)
    X = pd.DataFrame({"ymd": np.repeat(days, 30), "size": np.tile(np.arange(60) / 7, 50)})
    prep = Prep().fit(X)
    assert "ymd" in prep.integer_dates
    assert list(prep._value_at.values()) == ["size"]


def test_it_does_not_apply_without_a_repeated_number_nor_to_an_old_prep():
    X = _data().drop(columns="y")
    assert not FAMILIES["LinearValues"].applies(Prep().fit(X[["own", "kind"]]), X)
    prep = Prep().fit(X)
    assert FAMILIES["LinearValues"].applies(prep, X)
    for name in ("_value_at", "_value_width", "_rates_off_values"):
        del prep.__dict__[name]  # as an unpickled old one: the class defaults stand
    assert not FAMILIES["LinearValues"].applies(prep, X)


@pytest.mark.parametrize("kind", ["regression", "binary", "multiclass"])
def test_it_follows_the_values_and_explains_them(kind):
    df = _data(kind=kind)
    X, y = df.drop(columns="y"), df["y"].to_numpy()
    prep = Prep().fit(X)
    task = "regression" if kind == "regression" else "classification"
    classes = 3 if kind == "multiclass" else 2
    train, valid = slice(0, 4500), slice(4500, None)
    spec = FAMILIES["LinearValues"](task, classes)
    plain = FAMILIES["Linear"](task, classes)
    view, linear = prep.values(X), prep.linear(X)
    params = {**spec.defaults, "num_leaves": 4}
    model = spec.fit(params, view.iloc[train], y[train], view.iloc[valid], y[valid], Deadline(60))
    base = plain.fit(
        plain.defaults, linear.iloc[train], y[train], linear.iloc[valid], y[valid], Deadline(60)
    )
    pred = spec.predict(model, view.iloc[valid])
    other = plain.predict(base, linear.iloc[valid])
    if kind == "regression":
        error = lambda p: float(np.sqrt(np.mean((p - y[valid]) ** 2)))  # noqa: E731
        assert error(pred) < 0.3 * error(other)
    else:
        error = lambda p: float((p.argmax(axis=1) != y[valid]).mean())  # noqa: E731
        assert error(pred) < error(other) - 0.05
    restored = pickle.loads(pickle.dumps(model))
    np.testing.assert_array_equal(spec.predict(restored, view.iloc[valid]), pred)
    cut = spec.cut(model, 3)
    assert spec.rounds(cut) == 3 and cut.columns == model.columns
    assert spec.predict(cut, view.iloc[valid]).shape == pred.shape
    assert spec.size_bytes(model) <= FAMILIES["LinearValues"].coef_bytes(prep, classes) + 1e6

    trained = TrainedModel(
        task=task,
        target="y",
        classes_=None if task == "regression" else list(range(classes)),
        columns=prep.columns,
        leaderboard=None,
        trials=None,
        feature_importance=None,
        stop_reason="no_improvement",
        config=TrainConfig(target="y"),
        metrics={},
        prep=prep,
        members=[Member(spec, 1.0, [model], spec.name)],
    )
    c = explain.contributions(trained, X.iloc[valid].head(200))
    expected = pred[:200]
    if kind == "binary":
        expected = expected[:, 1:]
    elif kind == "regression":
        expected = expected[:, None]
    np.testing.assert_allclose(c.prediction, expected, atol=1e-6)
    importance = feature_importance(trained.members, prep)
    assert importance.index[0] == "hours"


def test_the_rates_of_a_number_read_by_its_values_are_held_constant():
    from fione.engine.features import ValueEncoding

    df = _data(kind="binary")
    X, y = df.drop(columns="y"), df["y"].to_numpy()
    prep = Prep().fit(X, [ValueEncoding([("hours", "value")])], y)
    rate = f"f{len(prep.feature_names) - 1}"
    assert prep._rates_off_values == (rate,)
    assert prep.linear(X)[rate].std() > 0 and (prep.values(X)[rate] == 0).all()


def test_it_joins_the_search_as_a_late_family():
    df = _data(2000, seed=2)
    config = TrainConfig(
        target="y", max_runtime_secs=300, stopping_rounds=1, stopping_tolerance=0.5
    )
    families = ["Linear", "LightGBM", "LinearBoost", "LinearValues"]
    model = AutoML(config, families=families).fit(df)
    assert "LinearValues" in set(model.trials["family"])
    assert model.predict(df.drop(columns="y")).shape == (2000,)


def test_it_comes_after_linear_boost_and_leaves_the_others_their_time_elsewhere():
    order, weights = automl_module.LATE_ORDER, automl_module.LATE_WEIGHTS
    assert order.index("LinearValues") == order.index("LinearOpen") + 1
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights["LinearValues"] == pytest.approx(1 / 16)
    # where it does not apply the others stand to one another as before it
    assert weights["LinearBoost"] / weights["LinearOpen"] == pytest.approx(15 / 16)
    assert weights["LinearSpline"] / weights["LinearBoost"] == pytest.approx(1 / 16)
