"""LightGBM_Levels: LightGBM that reads the columns of a few whole numbers as categories too."""

import pickle

import numpy as np
import pandas as pd
import pytest

from fione.engine.automl import AutoML
from fione.engine.config import NoModelError, TrainConfig
from fione.engine.explain import contributions
from fione.engine.prep import COPIED_LEVELS, MAX_COPIED_COLUMNS, Prep


def _data(rows=900, seed=0, noise=0.2):
    """The class is an arbitrary table of two numbers that are labels, but for a share ``noise``
    of the rows (so that boosting stops early and a fit is quick); ``x`` says nothing."""
    rng = np.random.default_rng(seed)
    a, b = rng.integers(0, 12, rows), rng.integers(0, 6, rows)
    code = np.where(rng.random(rows) < noise, rng.integers(0, 3, rows), (a * 7 + b * 5) % 3)
    return pd.DataFrame(
        {"a": a, "b": b, "x": rng.random(rows), "y": np.array(["red", "green", "blue"])[code]}
    )


def test_columns_of_a_few_whole_numbers_are_copied_as_categories():
    X = _data().drop(columns="y")
    X["many"] = np.arange(len(X)) % (COPIED_LEVELS + 1)
    X["flag"] = np.arange(len(X)) % 2
    prep = Prep().fit(X)
    view = prep.tree_levels(X)
    assert prep.copies_numbers
    assert list(view.columns) == [*prep.tree(X).columns, "f0_w", "f1_w"]
    assert view["f0_w"].dtype == "category" and view["f0"].dtype != "category"
    unseen = prep.tree_levels(X.head(2).assign(a=[0, 999]))["f0_w"]
    assert unseen.notna().tolist() == [True, False]


def test_no_copies_without_such_a_column_or_in_a_wide_table_of_them():
    rng = np.random.default_rng(0)
    assert not Prep().fit(pd.DataFrame({"x": rng.random(200)})).copies_numbers
    wide = pd.DataFrame(
        rng.integers(0, 5, (200, MAX_COPIED_COLUMNS + 1)),
        columns=[f"c{i}" for i in range(MAX_COPIED_COLUMNS + 1)],
    )
    assert not Prep().fit(wide).copies_numbers
    assert Prep().fit(wide.iloc[:, :MAX_COPIED_COLUMNS]).copies_numbers


def test_the_model_predicts_explains_and_survives_pickling():
    # One try; the time is generous, so that a loaded machine finishes it too.
    config = TrainConfig(target="y", max_runtime_secs=300, max_models=1, nfolds=3, cv_repeats=1)
    model = AutoML(config, families=["LightGBM_Levels"]).fit(_data())
    X = _data(rows=200, seed=1, noise=0)
    proba = model.predict_proba(X)
    assert (model.predict(X) == X["y"]).mean() > 0.9
    assert list(model.feature_importance.index[:2]) in (["a", "b"], ["b", "a"])
    found = contributions(model, X)
    assert found.values.shape == (200, 3, 3)
    assert np.allclose(found.values.sum(-1) + found.bias, proba.to_numpy(), atol=1e-6)
    again = pickle.loads(pickle.dumps(model))
    pd.testing.assert_frame_equal(again.predict_proba(X), proba)


def _searched(monkeypatch, data):
    """The families ``AutoML.fit`` hands to the search (which is stopped there)."""
    seen = []

    def spy(self, families, *args):
        seen.extend(families)
        raise NoModelError("stopped")

    monkeypatch.setattr(AutoML, "_search", spy)
    with pytest.raises(NoModelError):
        AutoML(TrainConfig(target="y", feature_engineering=False)).fit(data)
    return seen


def test_the_search_runs_it_after_lightgbm_only_where_there_is_a_column_to_copy(monkeypatch):
    families = _searched(monkeypatch, _data())
    assert families[families.index("LightGBM") + 1] == "LightGBM_Levels"
    plain = _data().assign(a=lambda d: d.a + d.x, b=lambda d: d.b + d.x)
    families = _searched(monkeypatch, plain)
    assert "LightGBM" in families and "LightGBM_Levels" not in families
