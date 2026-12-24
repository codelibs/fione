"""The search for inputs that make a model's prediction high, low or close to a value."""

import copy
from functools import cache

import numpy as np
import pandas as pd
import pytest
from predict_models import LABELS, binary, classifier, regressor, training_frame

from fione.engine import explain
from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.engine.prep import Prep
from fione.predict.batch import PredictInputError, batch_predict
from fione.predict.search_inputs import MAX_CHOICES, search_inputs

X, WIDTH, COLOR = "x", "幅", "color"
WIDE = {"min": -2, "max": 2}
EVERY = {X: WIDE, WIDTH: WIDE, COLOR: {"choices": ["red", "green", "blue"]}}


def predicted(model, row: dict, column: str = "predict") -> float:
    return float(batch_predict(model, pd.DataFrame([row]), [])[column].iloc[0])


def test_maximize_finds_the_high_corner_and_predicts_as_predict_does():
    model = regressor()
    found = search_inputs(model, EVERY, goal="maximize")
    best = found["candidates"][0]
    # value is about x + (color == "red") - 幅
    assert best["inputs"][X] > 1 and best["inputs"][WIDTH] < -1 and best["inputs"][COLOR] == "red"
    assert best["prediction"] == pytest.approx(predicted(model, best["inputs"]))
    scores = [c["prediction"] for c in found["candidates"]]
    assert len(scores) == 5 and scores == sorted(scores, reverse=True)
    assert found["trials"] == 200 and found["stopped"] == "trials"
    assert found["held"] == {} and found["typical_columns"] == []
    assert found == search_inputs(model, EVERY, goal="maximize")  # the seed is fixed


def test_candidates_are_distinct():
    found = search_inputs(regressor(), EVERY, goal="maximize", candidates=10)
    rows = [c["inputs"] for c in found["candidates"]]
    for i, a in enumerate(rows):
        for b in rows[i + 1 :]:
            assert a[COLOR] != b[COLOR] or max(abs(a[X] - b[X]), abs(a[WIDTH] - b[WIDTH])) > 0.2


def test_minimize_finds_the_low_corner():
    best = search_inputs(regressor(), EVERY, goal="minimize")["candidates"][0]["inputs"]
    assert best[X] < -1 and best[WIDTH] > 1 and best[COLOR] != "red"


def test_closest_comes_near_the_value():
    found = search_inputs(regressor(), EVERY, goal="closest", value=0.5)
    gaps = [abs(c["prediction"] - 0.5) for c in found["candidates"]]
    assert gaps[0] < 0.1 and gaps == sorted(gaps)


def test_a_classification_searches_the_probability_of_the_named_class():
    model = binary()
    found = search_inputs(model, EVERY, goal="maximize", class_name="yes")
    best = found["candidates"][0]
    assert best["prediction"] == pytest.approx(predicted(model, best["inputs"], "p_yes"))
    assert best["prediction"] > 0.8 and best["inputs"][X] > 0
    # the members' own probabilities: sharpened ones may have no input anywhere near 0.5
    plain = copy.copy(classifier())
    plain.temperature = 1.0
    near = search_inputs(plain, EVERY, goal="closest", value=0.5, class_name=LABELS[0])
    assert abs(near["candidates"][0]["prediction"] - 0.5) < 0.2


def test_columns_not_varied_hold_fixed_then_base_then_typical_values():
    model = regressor()
    base = pd.DataFrame({X: [9.0], WIDTH: [0.25], COLOR: ["blue"]})
    one = {X: WIDE}
    plain = search_inputs(model, one, goal="maximize")
    assert plain["typical_columns"] == [WIDTH, COLOR]
    assert plain["held"][WIDTH] == pytest.approx(training_frame()[WIDTH].median())
    assert plain["held"][COLOR] == training_frame()[COLOR].mode()[0]
    best = plain["candidates"][0]
    assert best["prediction"] == pytest.approx(predicted(model, plain["held"] | best["inputs"]))

    based = search_inputs(model, one, goal="maximize", base=base, fixed={COLOR: "red"})
    assert based["held"] == {WIDTH: 0.25, COLOR: "red"} and based["typical_columns"] == []

    lacking = search_inputs(model, one, goal="maximize", base=base.drop(columns=[COLOR]))
    assert lacking["held"][WIDTH] == 0.25 and lacking["typical_columns"] == [COLOR]


def test_integers_and_numeric_choices():
    model = regressor()
    vary = {X: {"min": -1.5, "max": 2.5, "integer": True}, WIDTH: {"choices": [-1, 0, 1]}}
    found = search_inputs(model, vary, goal="maximize", candidates=20)
    rows = [c["inputs"] for c in found["candidates"]]
    assert all(isinstance(r[X], int) and -1 <= r[X] <= 2 for r in rows)
    assert {r[WIDTH] for r in rows} <= {-1, 0, 1}
    assert len(rows) == len({(r[X], r[WIDTH]) for r in rows}) == 12  # every one there is


def test_an_empty_fixed_text_is_a_missing_value():
    blank = search_inputs(regressor(), {X: WIDE}, goal="maximize", fixed={COLOR: "", WIDTH: 0})
    null = search_inputs(regressor(), {X: WIDE}, goal="maximize", fixed={COLOR: None, WIDTH: 0})
    assert blank["candidates"] == null["candidates"] and blank["warnings"] == []


def test_warns_about_what_the_training_rows_did_not_hold():
    found = search_inputs(
        regressor(),
        {X: {"min": -50, "max": 50}, COLOR: {"choices": ["red", "pink"]}},
        goal="maximize",
        fixed={WIDTH: 98765},
    )
    kinds = {(w["column"], w["kind"]) for w in found["warnings"]}
    assert kinds == {(X, "outside_training"), (COLOR, "unseen_value"), (WIDTH, "outside_training")}
    held = next(w for w in found["warnings"] if w["column"] == WIDTH)
    assert "98765" not in held["message"]  # a held value is not quoted

    inside = search_inputs(regressor(), {X: {"min": -1, "max": 1}}, goal="maximize")
    assert inside["warnings"] == []


@cache
def dated_model():
    """A model that reads a date, a duration and a text of many different values."""
    frame = training_frame()
    n = len(frame)
    frame["day"] = pd.date_range("2024-01-01", periods=n, freq="D").strftime("%Y-%m-%d")
    frame["kept"] = [f"{1 + i % 5} years" for i in range(n)]
    frame["code"] = ["often" if i % 3 == 0 else f"c{i % 250}" for i in range(n)]
    config = TrainConfig(target="value", max_runtime_secs=30, max_models=1, nfolds=3)
    return AutoML(config, lambda event: None, families=["LightGBM"]).fit(
        frame.drop(columns=["判定"])
    )


def test_typical_values_of_a_date_a_duration_and_a_frequency_column():
    model = dated_model()
    assert model.prep.typical("code") == "often"
    assert model.prep.typical("kept") == "1095.75 days"  # 3 years of 365.25 days
    found = search_inputs(model, {X: WIDE}, goal="maximize", trials=20)
    assert set(found["typical_columns"]) == set(model.columns) - {X}
    assert found["held"]["day"].startswith("2024-05-2")  # the middle of 300 days
    best = found["candidates"][0]
    assert best["prediction"] == pytest.approx(predicted(model, found["held"] | best["inputs"]))

    dates = search_inputs(
        model, {"day": {"choices": ["2024-02-01", "2031-01-01"]}}, goal="maximize", trials=20
    )
    assert [(w["column"], w["kind"]) for w in dates["warnings"]] == [("day", "range_unknown")]


def test_the_typical_value_of_a_whole_number_date_is_a_date():
    days = [*range(20240122, 20240132), *range(20240201, 20240211)]
    frame = pd.DataFrame({"day": days * 5, "x": np.arange(100.0)})
    prep = Prep().fit(frame)
    assert prep.integer_dates == {"day": "%Y%m%d"}
    assert frame["day"].median() == 20240166  # no date
    assert prep.typical("day") == 20240116  # January 2024 and the middle day, the 16th


def test_a_time_column_that_keeps_no_dates_needs_a_value():
    frame = pd.DataFrame(
        {
            "when": pd.date_range("2020-01-01", periods=100, freq="D"),
            "counter": np.arange(100),
            "x": np.random.default_rng(0).normal(size=100),
        }
    )
    prep = Prep().fit(frame, trend="when")
    assert prep.trend_column == "when"
    assert prep.typical("when") is None


def test_the_time_limit_stops_the_search_after_one_batch():
    found = search_inputs(regressor(), EVERY, goal="maximize", time_limit=0)
    assert found["stopped"] == "time" and found["trials"] == 20 and found["candidates"]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"vary": {}}, "at least one"),
        ({"vary": {"nope": WIDE}}, "does not read"),
        ({"vary": {X: {"min": 1}}}, "min and max"),
        ({"vary": {X: {"min": 2, "max": 1}}}, "no value from min to max"),
        ({"vary": {X: {"min": 0.2, "max": 0.8, "integer": True}}}, "no value from min"),
        ({"vary": {X: {"min": 0, "max": float("inf")}}}, "are numbers"),
        ({"vary": {X: {"min": 0, "max": 1, "step": 1}}}, "min and max"),
        ({"vary": {X: {"choices": ["a"]}}}, "give numbers"),
        ({"vary": {X: {"choices": []}}}, "choices must be a list"),
        ({"vary": {X: [1, 2]}}, "min and max, or choices"),
        ({"vary": {COLOR: {"min": 0, "max": 1}}}, "give choices"),
        ({"vary": {COLOR: {"choices": [None]}}}, "choices must be"),
        ({"vary": {COLOR: {"choices": ["r"] * (MAX_CHOICES + 1)}}}, "at most"),
        ({"fixed": {X: 1}}, "both varied and fixed"),
        ({"fixed": {"nope": 1}}, "does not read the fixed"),
        ({"fixed": {WIDTH: True}}, "not true or false"),
        ({"fixed": {WIDTH: [1]}}, "single value"),
        ({"fixed": {WIDTH: "abc"}}, "must hold numbers"),
        ({"goal": "best"}, "goal must be"),
        ({"goal": "closest"}, "give value"),
        ({"value": 1}, "give value"),
        ({"class_name": "a"}, "not one"),
        ({"trials": 0}, "trials"),
        ({"candidates": 21}, "candidates"),
    ],
)
def test_a_request_the_model_cannot_take_is_refused(kwargs, message):
    request = {"vary": {X: WIDE}, "goal": "maximize"} | kwargs
    vary = request.pop("vary")
    with pytest.raises(PredictInputError, match=message):
        search_inputs(regressor(), vary, **request)


def test_the_classes_of_a_refused_request_are_not_listed():
    for class_name in (None, "maybe"):
        with pytest.raises(PredictInputError) as refused:
            search_inputs(binary(), {X: WIDE}, goal="maximize", class_name=class_name)
        assert "yes" not in str(refused.value)
    with pytest.raises(PredictInputError, match="probability"):
        search_inputs(binary(), {X: WIDE}, goal="closest", value=2, class_name="yes")


def test_a_base_row_without_a_number_is_refused_without_its_value():
    base = pd.DataFrame({WIDTH: ["cell-value"], COLOR: ["red"]})
    with pytest.raises(PredictInputError) as refused:
        search_inputs(regressor(), {X: WIDE}, goal="maximize", base=base)
    assert WIDTH in str(refused.value) and "cell-value" not in str(refused.value)


@pytest.mark.parametrize("where", ["fixed", "choices"])
def test_long_texts_are_predicted_in_smaller_batches(where, monkeypatch):
    model = classifier()
    text_column = next(c for c in model.columns if c not in model.prep.numeric_columns)
    number = next(c for c in model.columns if c in model.prep.numeric_columns)
    long = "word " * 100
    sizes = []

    def counting(model, frame, *args):
        sizes.append(len(frame))
        return batch_predict(model, frame, *args)

    monkeypatch.setattr("fione.predict.search_inputs.batch_predict", counting)
    monkeypatch.setattr(explain, "TEXT_CHARS", 3 * len(long))
    vary = {number: {"min": 0, "max": 1}}
    fixed = {}
    if where == "fixed":
        fixed[text_column] = long
    else:
        vary[text_column] = {"choices": [long, "a"]}
    found = search_inputs(model, vary, goal="maximize", class_name=LABELS[1], fixed=fixed, trials=7)
    assert found["trials"] == 7 and sizes == [3, 3, 1]
