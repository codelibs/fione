"""Which algorithms are searched, row weights and monotone constraints."""

import numpy as np
import pandas as pd
import pytest

from fione.engine import search
from fione.engine.automl import AutoML
from fione.engine.config import ConfigError, TrainConfig
from fione.tools import builtin


def fit(df, **config):
    config.setdefault("max_runtime_secs", 600)
    config.setdefault("max_models", 2)
    return AutoML(TrainConfig(**config)).fit(df)


def families(model) -> set[str]:
    return set(model.leaderboard["family"]) - {"Ensemble"}


@pytest.fixture(scope="module")
def binary():
    rng = np.random.default_rng(0)
    x = rng.random((300, 3))
    y = (x[:, 0] + 0.3 * rng.standard_normal(300) > 0.5).astype(int)
    return pd.DataFrame({"a": x[:, 0], "b": x[:, 1], "c": x[:, 2], "y": y})


def test_only_the_algorithms_asked_for_are_searched(binary):
    model = fit(binary, target="y", algorithms=["LightGBM", "Linear"], max_models=12)
    found = families(model)
    assert found and all(f.startswith(("LightGBM", "Linear")) for f in found)


def test_excluded_algorithms_are_not_searched(binary):
    model = fit(binary, target="y", exclude_algorithms=["LightGBM", "CatBoost"], max_models=12)
    found = families(model)
    assert found and not any(f.startswith(("LightGBM", "CatBoost")) for f in found)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"algorithms": ["Forest"]}, "algorithms must"),
        ({"algorithms": []}, "algorithms must"),
        ({"exclude_algorithms": "XGBoost"}, "exclude_algorithms must"),
        ({"algorithms": ["XGBoost"], "exclude_algorithms": ["XGBoost"]}, "not both"),
        (
            {
                "exclude_algorithms": [
                    "Linear",
                    "LightGBM",
                    "XGBoost",
                    "CatBoost",
                    "RandomForest",
                    "ExtraTrees",
                    "DeepLearning",
                ]
            },
            "no algorithm is left",
        ),
        ({"algorithms": ["DeepLearning"], "quantile": 0.5}, "no algorithm is left"),
    ],
)
def test_bad_algorithm_choices(binary, options, message):
    with pytest.raises(ConfigError, match=message):
        fit(binary, target="y", **options)


def weighted_data():
    """Rows of two kinds: y follows x in one and goes against it in the other."""
    rng = np.random.default_rng(0)
    x = rng.random(400)
    up = np.arange(400) % 2 == 0
    y = np.where(up, x, 1 - x) + 0.02 * rng.standard_normal(400)
    return pd.DataFrame({"x": x, "w": np.where(up, 1.0, 0.0), "y": y}), up


def test_row_weights_say_which_rows_are_learned_from():
    df, up = weighted_data()
    model = fit(df, target="y", weight_column="w", algorithms=["LightGBM"])
    assert "w" not in model.columns
    predicted = np.asarray(model.predict(pd.DataFrame({"x": [0.1, 0.9]})))
    assert predicted[0] < 0.3 and predicted[1] > 0.7
    flipped = fit(
        df.assign(w=1.0 - df["w"]), target="y", weight_column="w", algorithms=["LightGBM"]
    )
    predicted = np.asarray(flipped.predict(pd.DataFrame({"x": [0.1, 0.9]})))
    assert predicted[0] > 0.7 and predicted[1] < 0.3


@pytest.mark.parametrize("bad", [-1.0, np.nan, np.inf, "much"])
def test_a_weight_that_is_no_weight_is_refused(bad):
    df, _ = weighted_data()
    df["w"] = df["w"].astype(object)
    df.loc[0, "w"] = bad
    with pytest.raises(ConfigError, match="weight column 'w'"):
        fit(df, target="y", weight_column="w")


def test_weights_that_are_all_zero_or_missing_column_are_refused():
    df, _ = weighted_data()
    with pytest.raises(ConfigError, match="weight column 'w'"):
        fit(df.assign(w=0.0), target="y", weight_column="w")
    with pytest.raises(ConfigError, match="weight column 'z' is not in the data"):
        fit(df, target="y", weight_column="z")


def wavy(classification: bool):
    """A relation that rises overall but dips on the way."""
    rng = np.random.default_rng(0)
    x, other = rng.random(600), rng.random(600)
    y = x + 0.4 * np.sin(12 * x) + 0.1 * other + 0.05 * rng.standard_normal(600)
    if classification:
        y = (y > np.median(y)).astype(int)
    return pd.DataFrame({"x": x, "other": other, "y": y})


def values(model, grid: pd.DataFrame, classification: bool) -> np.ndarray:
    if classification:
        return np.asarray(model.predict_proba(grid))[:, 1]
    return np.asarray(model.predict(grid))


def curve(model, classification: bool, other: float) -> np.ndarray:
    grid = pd.DataFrame({"x": np.linspace(0, 1, 200), "other": other})
    return values(model, grid, classification)


@pytest.mark.parametrize("classification", [False, True])
@pytest.mark.parametrize("algorithm", ["LightGBM", "XGBoost", "CatBoost"])
def test_predictions_never_go_against_a_constraint(algorithm, classification):
    df = wavy(classification)
    for sign in (1, -1):
        data = df if sign == 1 else df.assign(x=-df["x"])
        model = fit(data, target="y", algorithms=[algorithm], monotone_constraints={"x": sign})
        for other in (0.1, 0.9):
            grid = pd.DataFrame({"x": np.linspace(0, 1, 200) * sign, "other": other})
            out = values(model, grid, classification)
            assert (np.diff(out) >= -1e-9).all()  # the grid runs the way of the constraint


@pytest.mark.parametrize("algorithm", ["LightGBM", "XGBoost", "CatBoost"])
def test_a_constraint_holds_beside_a_column_of_categories(algorithm):
    rng = np.random.default_rng(1)
    x, other = rng.uniform(0, 3, 1500), rng.uniform(0, 3, 1500)
    y = x + 1.5 * np.sin(4 * x) + x * other + rng.normal(0, 0.3, 1500)
    df = pd.DataFrame({"x": x, "other": other, "kind": rng.choice(["a", "b", "c"], 1500), "y": y})
    model = fit(df, target="y", algorithms=[algorithm], monotone_constraints={"x": 1})
    for other, kind in ((0.5, "a"), (2.0, "b"), (1.0, "c")):
        grid = pd.DataFrame({"x": np.linspace(0, 3, 301), "other": other, "kind": kind})
        assert (np.diff(values(model, grid, False)) >= -1e-9).all(), kind


def test_only_algorithms_that_can_hold_a_constraint_are_searched():
    model = fit(wavy(False), target="y", monotone_constraints={"x": 1}, max_models=12)
    found = families(model)
    assert found and all(f.startswith(("LightGBM", "XGBoost", "CatBoost")) for f in found)
    assert not found & {"LightGBM_Levels"}
    assert curve(model, False, 0.5)[-1] > curve(model, False, 0.5)[0]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"monotone_constraints": {"x": 2}}, "monotone_constraints must"),
        ({"monotone_constraints": ["x"]}, "monotone_constraints must"),
        ({"monotone_constraints": {"y": 1}}, "monotone_constraints cannot name the target"),
        ({"monotone_constraints": {"z": 1}}, "not an input"),
        ({"monotone_constraints": {"kind": 1}}, "not a column of numbers"),
        ({"monotone_constraints": {"x": 1}, "quantile": 0.5}, "quantile"),
        ({"monotone_constraints": {"x": 1}, "algorithms": ["Linear"]}, "no algorithm is left"),
    ],
)
def test_bad_constraints(options, message):
    df = wavy(False).assign(kind=lambda d: np.where(d["x"] > 0.5, "a", "b"))
    with pytest.raises(ConfigError, match=message):
        fit(df, target="y", **options)


def test_constraints_need_a_number_or_two_classes():
    df = wavy(False)
    df["y"] = pd.qcut(df["y"], 3, labels=["low", "mid", "high"]).astype(str)
    with pytest.raises(ConfigError, match="more than two classes"):
        fit(df, target="y", monotone_constraints={"x": 1})


def test_the_scores_are_weighted():
    df, up = weighted_data()
    model = fit(df, target="y", weight_column="w", algorithms=["LightGBM"])
    # the rows of weight 0 go against the others: unweighted, no model could score this well
    assert model.metrics["rmse"] < 0.1


def test_kept_predictions_stay_with_their_rows_under_weights():
    rng = np.random.default_rng(0)
    x, w = rng.uniform(-2, 2, 300), rng.integers(0, 4, 300)
    df = pd.DataFrame({"x": x, "w": w, "y": 10 * x + rng.normal(0, 0.1, 300)})
    model = fit(
        df, target="y", weight_column="w", algorithms=["LightGBM"], keep_cv_predictions=True
    )
    kept = np.asarray(model.cv_predictions, dtype="float64")
    assert np.isnan(kept[w == 0]).all()  # validated no time at all
    assert np.isfinite(kept[w > 1]).all()
    assert np.nanmedian(np.abs(kept - df["y"])) < 3.0  # (about 10 when the rows are mixed up)


def test_a_constraint_on_two_classes_holds_for_the_second_in_sorted_order():
    rng = np.random.default_rng(0)
    x = rng.uniform(-2, 2, 300)
    y = np.where(x + rng.normal(0, 0.7, 300) > 0, "churn", "stay")  # "churn" rises with x
    model = fit(pd.DataFrame({"x": x, "y": y}), target="y", monotone_constraints={"x": 1})
    proba = model.predict_proba(pd.DataFrame({"x": np.linspace(-2, 2, 21)}))
    assert (np.diff(proba["stay"]) >= -1e-9).all()


def test_every_repeat_validates_the_same_weighted_rows():
    y = np.arange(100) % 2
    folds = search.repeat_folds(y, "classification", 5, repeats=3)
    weighted = search.weighted_folds(folds, np.where(np.arange(100) % 3 == 0, 1.5, 0.75))
    runs = [np.sort(np.concatenate([v for _, v in weighted[r : r + 5]])) for r in (0, 5, 10)]
    assert np.array_equal(runs[0], runs[1]) and np.array_equal(runs[0], runs[2])
    assert len(runs[0]) == 100


def test_weighted_folds_take_rows_of_equal_weight_once():
    folds = [(np.array([0, 1]), np.array([2, 3, 4]))]
    assert search.weighted_folds(folds, np.full(5, 3.0))[0][1].tolist() == [2, 3, 4]
    taken = search.weighted_folds(folds, np.array([1, 1, 0.0, 2.0, 1.0]))[0][1].tolist()
    assert taken == [3, 3, 4]


def test_prediction_needs_no_weight_column():
    df, _ = weighted_data()
    model = fit(df, target="y", weight_column="w", algorithms=["LightGBM"])
    assert "w" not in model.columns
    assert len(model.predict(df.drop(columns=["w", "y"]))) == len(df)


def test_job_events_name_the_constrained_columns():
    config = {"monotone_constraints": {"price": -1}}
    shown = builtin._event_value("config", config, "config", False, 0, False)
    assert shown == {"monotone_constraints": {"price": -1}}
