"""LightGBM_Levels: LightGBM that reads the columns of a few whole numbers as categories too."""

import pickle

import numpy as np
import pandas as pd

from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.engine.explain import contributions
from fione.engine.prep import COPIED_LEVELS, MAX_COPIED_COLUMNS, Prep


def _data(rows=1500, seed=0):
    """The class is an arbitrary table of two numbers that are labels; ``x`` says nothing."""
    rng = np.random.default_rng(seed)
    a, b = rng.integers(0, 40, rows), rng.integers(0, 12, rows)
    return pd.DataFrame(
        {
            "a": a,
            "b": b,
            "x": rng.random(rows),
            "y": np.array(["red", "green", "blue"])[(a * 7 + b * 5) % 3],
        }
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
    data = _data()
    config = TrainConfig(target="y", max_runtime_secs=60, max_models=3)
    model = AutoML(config, families=["LightGBM_Levels"]).fit(data)
    X = _data(rows=200, seed=1)
    proba = model.predict_proba(X)
    assert (model.predict(X) == X["y"]).mean() > 0.9
    assert list(model.feature_importance.index[:2]) in (["a", "b"], ["b", "a"])
    found = contributions(model, X)
    assert found.values.shape == (200, 3, 3)
    assert np.allclose(found.values.sum(-1) + found.bias, proba.to_numpy(), atol=1e-6)
    again = pickle.loads(pickle.dumps(model))
    pd.testing.assert_frame_equal(again.predict_proba(X), proba)


def test_the_search_runs_it_beside_lightgbm_only_where_there_is_a_column_to_copy():
    config = TrainConfig(target="y", max_runtime_secs=90, max_models=8, feature_engineering=False)
    tried = set(AutoML(config).fit(_data()).leaderboard["model"])
    assert any(name.startswith("LightGBM_Levels") for name in tried)
    plain = _data().assign(a=lambda d: d.a + d.x, b=lambda d: d.b + d.x)
    tried = set(AutoML(config).fit(plain).leaderboard["model"])
    assert not any(name.startswith("LightGBM_Levels") for name in tried)
