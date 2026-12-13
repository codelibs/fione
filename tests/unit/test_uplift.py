import json

import numpy as np
import pandas as pd
import pytest
from test_modules import run_op

from fione.modules import uplift
from fione.modules.registry import ModuleContext, ModuleError, get_builtin
from fione.schema import validate_args


def campaign(rows: int = 4000, seed: int = 0) -> tuple[pd.DataFrame, np.ndarray]:
    """Rows of a random test: the action raises the outcome by ``effect``, which is large for
    young customers of one region and nothing for the rest."""
    rng = np.random.default_rng(seed)
    age = rng.integers(20, 70, rows)
    region = rng.choice(["north", "south"], rows)
    treated = rng.integers(0, 2, rows)
    effect = np.where((age < 40) & (region == "north"), 0.4, 0.0)
    bought = (rng.random(rows) < 0.2 + 0.2 * (age > 55) + effect * treated).astype(int)
    df = pd.DataFrame({"age": age, "region": region, "treated": treated, "bought": bought})
    return df, effect


def curve(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    module = get_builtin("uplift_curve")
    params = {"score": "score", "treatment": "treated", "target": "bought"}
    out = module.run(df, validate_args(module.params, params), ModuleContext())
    return out.df, out.notes[0]


TRAIN = {"target": "bought", "treatment": "treated"}


def test_the_ranking_finds_whom_the_action_changes():
    df, effect = campaign()
    out, state = run_op("uplift_train", df, TRAIN | {"output_columns": ["age"]})
    assert list(out.columns) == ["uplift", "outcome_if_treated", "outcome_if_not", "age"]
    assert out["uplift"][effect > 0].mean() > 0.25
    assert abs(out["uplift"][effect == 0].mean()) < 0.1
    np.testing.assert_allclose(out["uplift"], out["outcome_if_treated"] - out["outcome_if_not"])

    found = curve(df.assign(score=out["uplift"]))[1]
    random = curve(df.assign(score=np.random.default_rng(1).random(len(df))))[1]
    assert found["qini_coefficient"] > 0.02 > abs(random["qini_coefficient"])
    assert found["auuc"] > random["auuc"]


def test_columns_no_one_named_are_left_out_where_they_cannot_be_read():
    df, _ = campaign(1500)
    df["id"] = [f"c{i}" for i in range(len(df))]
    df["joined"] = pd.Timestamp("2026-01-01")
    out, state = run_op("uplift_train", df, TRAIN)
    assert state["columns"] == ["age", "region"] and len(out) == len(df)
    module = get_builtin("uplift_train")
    notes = module.run(df, validate_args(module.params, TRAIN), ModuleContext()).notes
    assert [note["columns"] for note in notes] == [["id", "joined"]]
    with pytest.raises(ModuleError, match="column 'id' has over"):
        run_op("uplift_train", df, TRAIN | {"columns": ["id"]})


def test_the_scored_training_rows_can_be_measured():
    df, _ = campaign()
    out, _ = run_op("uplift_train", df, TRAIN | {"output_columns": ["treated", "bought"]})
    params = {"score": "uplift", "treatment": "treated", "target": "bought"}
    result, _ = run_op("uplift_curve", out, params)
    assert result["qini"].iloc[50] > result["qini_random"].iloc[50]


def test_other_rows_are_scored_from_the_stored_models():
    df, _ = campaign()
    _, state = run_op("uplift_train", df, TRAIN)
    state = json.loads(json.dumps(state))
    other = pd.DataFrame(
        {"region": ["north", "south", "east", None], "age": [25.0, 25.0, 25.0, np.nan]}
    )
    out, _ = run_op("uplift_predict", other, {"module_model_id": 1}, state=state)
    assert out["uplift"][0] > 0.2 > abs(out["uplift"][1])
    assert np.isfinite(out["uplift"]).all()

    with pytest.raises(ModuleError, match="missing columns"):
        run_op("uplift_predict", other[["age"]], {"module_model_id": 1}, state=state)


def test_the_stored_trees_predict_as_the_library_does():
    """Numbers with gaps and zeros, and a text column with many values: the two kinds of split."""
    rng = np.random.default_rng(0)
    n = 3000
    x = np.column_stack(
        [rng.normal(size=n), rng.integers(0, 3, n), rng.integers(0, 40, n), rng.random(n)]
    )
    y = ((x[:, 0] > 0) ^ (x[:, 2] % 3 == 0) | (x[:, 1] == 0)).astype(float)
    x[rng.random(n) < 0.1, 0] = np.nan
    for binary in (True, False):
        booster = uplift._fit(x, y, [2], binary, 0)
        trees = json.loads(json.dumps(uplift._trees(booster)))
        assert any(found for tree in trees for found in tree["categories"])
        rows = x.copy()
        rows[:500, :] = np.nan
        rows[500:600, 2] = 1000.0
        rows[600:700, :] = 0.0
        found = uplift._predict(rows, [uplift._checked(tree, 4) for tree in trees], binary)
        np.testing.assert_allclose(found, booster.predict(rows), rtol=0, atol=1e-12)


def test_numbers_learned_as_text_are_found_again():
    df, _ = campaign()
    df["code"] = np.where(df["age"] < 40, "1", "2")
    _, state = run_op("uplift_train", df.drop(columns="age"), TRAIN)
    other = pd.DataFrame({"region": ["north", "north"], "code": [1.0, 2.0]})
    out, _ = run_op("uplift_predict", other, {"module_model_id": 1}, state=state)
    assert out["uplift"][0] > 0.2 > abs(out["uplift"][1])
    huge = pd.DataFrame({"region": ["north"], "code": [1e20]})  # no integer holds it
    out, _ = run_op("uplift_predict", huge, {"module_model_id": 1}, state=state)
    assert np.isfinite(out["uplift"]).all()


def test_a_damaged_state_is_refused():
    df, _ = campaign(200)
    _, state = run_op("uplift_train", df, TRAIN)
    state = json.loads(json.dumps(state))
    tree = state["treated"][0]

    def refused(**changed):
        with pytest.raises(ModuleError, match="damaged|not an uplift|missing columns"):
            run_op("uplift_predict", df, {"module_model_id": 1}, state=state | changed)

    def with_tree(**changed):
        refused(treated=[tree | changed])

    nodes = len(tree["feature"])
    with_tree(left=[0] * nodes)  # a walk that would never end
    with_tree(left=[500] * nodes)
    with_tree(feature=[1000] * nodes)
    with_tree(value=[[0.0]] * nodes)
    with_tree(categories=[["a"]] * nodes)
    refused(treated=[tree] * 101)
    refused(treated="x")
    refused(treated=5)
    refused(columns=["age"])
    refused(columns=[["age"], "region", "x"])
    refused(categories=["region"])
    refused(categories={"region": ["north", "north"]})
    refused(categories={"region": 5})
    refused(binary="yes")
    refused(type="kmeans")


def test_a_number_outcome_is_a_difference_of_values():
    rng = np.random.default_rng(0)
    x, treated = rng.random(2000), rng.integers(0, 2, 2000)
    spend = 10 + 5 * treated * (x > 0.5) + rng.normal(0, 1, 2000)
    df = pd.DataFrame({"x": x, "treated": treated.astype(bool), "spend": spend})
    out, _ = run_op("uplift_train", df, {"target": "spend", "treatment": "treated"})
    assert out["uplift"][x > 0.6].mean() == pytest.approx(5, abs=0.5)
    assert out["uplift"][x < 0.4].mean() == pytest.approx(0, abs=0.5)


def test_the_curve_counts_the_extra_outcomes_of_the_rows_ranked_first():
    df = pd.DataFrame({"score": [4, 4, 3, 2], "treated": [1, 0, 1, 0], "bought": [1, 0, 1, 1]}).loc[
        np.repeat([0, 1, 2, 3], 20)
    ]
    out, note = curve(df)
    assert list(out.columns) == ["share_targeted", "rows", "uplift", "qini", "qini_random"]
    at = out.set_index("share_targeted")
    assert at.loc[0.5, "uplift"] == 1.0 and at.loc[0.5, "qini"] == 20.0
    assert at.loc[1.0, "uplift"] == 0.5 and at.loc[1.0, "qini"] == 20.0
    assert at.loc[1.0, "rows"] == 80 and at.loc[1.0, "qini_random"] == 20.0
    assert note["qini_coefficient"] == pytest.approx(0.25)


@pytest.mark.parametrize(
    ("change", "params", "message"),
    [
        ({"treated": 1}, TRAIN, "at least 20 rows"),
        ({"treated": 2}, TRAIN, "must hold 1"),
        ({"bought": 0}, TRAIN, "one value only"),
        ({"bought": "yes"}, TRAIN, "must hold numbers"),
        ({"bought": np.nan}, TRAIN, "a value on every row"),
        ({}, TRAIN | {"columns": ["age", "bought"]}, "cannot be inputs"),
        ({}, TRAIN | {"treatment": "bought"}, "two columns"),
        ({}, TRAIN | {"treatment": "none"}, "unknown columns"),
        (
            {"when": pd.Timestamp("2026-01-01")},
            TRAIN | {"columns": ["age", "when"]},
            "column 'when' must hold numbers",
        ),
    ],
)
def test_rows_that_cannot_show_an_effect_are_refused(change, params, message):
    df, _ = campaign(100)
    with pytest.raises(ModuleError, match=message):
        run_op("uplift_train", df.assign(**change), params)
