"""The impute modules: missing numbers filled by a rule learned on the training rows."""

import json

import numpy as np
import pandas as pd
import pytest

from fione.modules.registry import TRAIN_FOR, ModuleContext, ModuleError, get_builtin
from fione.schema import validate_args


def _run(op, df, params=None, state=None):
    module = get_builtin(op)
    out = module.run(
        df.copy(), validate_args(module.params, params or {}), ModuleContext(None, state)
    )
    return out.df, out.state


def _related(n=2_000, seed=0, gaps=0.2):
    """``y`` is close to ``2 * x + 1``; a share of the cells of both is missing."""
    rng = np.random.default_rng(seed)
    x = rng.normal(10, 3, n)
    full = pd.DataFrame({"x": x, "y": 2 * x + 1 + rng.normal(0, 0.1, n)})
    holes = full.mask(rng.uniform(size=full.shape) < gaps)
    keep = holes.notna().any(axis=1)
    return full[keep].reset_index(drop=True), holes[keep].reset_index(drop=True)


@pytest.mark.parametrize("method", ["mean", "median"])
def test_a_column_statistic_fills_the_gaps_and_keeps_the_rest(method):
    df = pd.DataFrame({"a": [1.0, np.nan, 2.0, 9.0], "name": ["p", None, "r", "s"]})
    out, state = _run("impute_train", df, {"method": method})
    fill = 4.0 if method == "mean" else 2.0
    assert out["a"].tolist() == [1.0, fill, 2.0, 9.0]
    assert out["name"].tolist() == df["name"].tolist()
    later, _ = _run("impute_predict", df.iloc[[1]], {"module_model_id": 1}, state)
    assert later["a"].tolist() == [fill]


def test_iterative_fills_from_the_other_columns():
    full, holes = _related()
    out, state = _run("impute_train", holes)
    assert not out.isna().any().any()
    gaps = holes["y"].isna()
    error = np.sqrt(((out["y"] - full["y"])[gaps] ** 2).mean())
    assert error < 0.3  # the mean would be off by about 6
    observed = holes.notna()
    assert np.array_equal(out.to_numpy()[observed], holes.to_numpy()[observed])
    rebuilt = json.loads(json.dumps(state))
    again, _ = _run("impute_predict", holes, {"module_model_id": 1}, rebuilt)
    pd.testing.assert_frame_equal(again, out)


def test_a_column_complete_in_training_is_filled_later():
    full, _ = _related()
    _, state = _run("impute_train", full)
    out, _ = _run("impute_predict", full.assign(x=np.nan).head(20), {"module_model_id": 1}, state)
    assert np.abs(out["x"] - full["x"].head(20)).max() < 0.5


def test_a_filled_value_stays_within_the_range_seen():
    full, _ = _related()
    _, state = _run("impute_train", full)
    far = pd.DataFrame({"x": [1_000.0], "y": [np.nan]})
    out, _ = _run("impute_predict", far, {"module_model_id": 1}, state)
    assert out["y"].iloc[0] == pytest.approx(full["y"].max())


def test_whole_numbers_with_gaps_and_columns_without_any():
    df = pd.DataFrame({"a": pd.array([1, None, 3], dtype="Int64"), "b": [4, 5, 6]})
    out, _ = _run("impute_train", df, {"columns": ["a", "b"], "method": "mean"})
    assert out["a"].tolist() == [1.0, 2.0, 3.0]
    assert out["b"].dtype == df["b"].dtype


@pytest.mark.parametrize(
    "df, params, message",
    [
        (
            pd.DataFrame({"a": [np.nan, np.nan], "b": [1.0, 2.0]}),
            {"columns": ["a", "b"]},
            "no values",
        ),
        (pd.DataFrame({"name": ["a", "b"]}), {}, "no number columns"),
        (pd.DataFrame(np.ones((3, 201)), columns=[f"c{i}" for i in range(201)]), {}, "200"),
    ],
)
def test_unusable_input_is_refused(df, params, message):
    with pytest.raises(ModuleError, match=message):
        _run("impute_train", df, params)


def test_the_predict_module_takes_an_impute_model_only():
    assert TRAIN_FOR["impute_predict"] == "impute_train"
    with pytest.raises(ModuleError, match="not a missing-value model"):
        _run(
            "impute_predict", pd.DataFrame({"a": [1.0]}), {"module_model_id": 1}, {"type": "kmeans"}
        )


@pytest.mark.parametrize(
    "change",
    [
        {"fill": [float("nan"), 1.0]},
        {"low": [float("inf"), 0.0]},
        {"coefficients": [[0.0, float("nan")], [1.0, 0.0]]},
        {"fill": 5},
        {"fill": [[1.0, 2.0], [3.0, 4.0]]},
        {"iterations": True},
        {"iterations": 101},
        {"columns": "xy"},
    ],
)
def test_a_damaged_state_is_refused(change):
    _, holes = _related(200)
    _, state = _run("impute_train", holes)
    with pytest.raises(ModuleError, match="damaged"):
        _run("impute_predict", holes, {"module_model_id": 1}, {**state, **change})


def test_a_statistic_over_many_columns_keeps_a_small_state():
    df = pd.DataFrame(np.arange(7_500.0).reshape(5, 1_500), columns=[f"c{i}" for i in range(1_500)])
    df.iloc[0, 0] = np.nan
    _, state = _run("impute_train", df, {"method": "mean"})
    assert len(json.dumps(state)) < 1_000_000
    out, _ = _run("impute_predict", df, {"module_model_id": 1}, json.loads(json.dumps(state)))
    assert not out.isna().any().any()
