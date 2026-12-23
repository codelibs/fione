import copy
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from predict_models import (
    LABELS,
    binary,
    classifier,
    features,
    padded_text_regressor,
    question_text_regressor,
    regressor,
    thousands_text_regressor,
)

from fione.engine import explain
from fione.predict import PredictInputError, batch, batch_predict, predict_chunks

PROBA = [f"p_{label}" for label in sorted(LABELS)]


@pytest.fixture(scope="module")
def cls():
    return classifier()


@pytest.fixture(scope="module")
def reg():
    return regressor()


def test_columns_are_prediction_then_probabilities_then_the_inputs(cls):
    df = features()
    out = batch_predict(cls, df)
    assert list(out.columns) == ["predict", *PROBA, *df.columns]
    assert set(out["predict"]) <= set(LABELS)
    pd.testing.assert_frame_equal(out[list(df.columns)], df.reset_index(drop=True))


def test_predictions_equal_the_models_own(cls):
    df = features(50)
    out = batch_predict(cls, df)
    assert (out["predict"] == cls.predict(df).to_numpy()).all()
    np.testing.assert_allclose(out[PROBA].to_numpy(), cls.predict_proba(df).to_numpy())


def test_a_balanced_model_is_labelled_as_its_own_predict_does(cls):
    skewed = copy.copy(cls)
    skewed.class_prior = np.array([0.8, 0.1, 0.1])
    df = features(200)
    out = batch_predict(skewed, df)
    assert (out["predict"] == skewed.predict(df).to_numpy()).all()
    assert (out["predict"] != cls.predict(df).to_numpy()).any()


def test_probabilities_sum_to_one(cls):
    out = batch_predict(cls, features(100))
    assert np.allclose(out[PROBA].sum(axis=1), 1.0, atol=1e-6)


def test_row_order_and_count_follow_the_input_whatever_its_index(cls):
    df = features(30)
    df.index = np.random.default_rng(0).permutation(np.arange(100, 130))
    out = batch_predict(cls, df)
    assert list(out.index) == list(range(30))
    expected = cls.predict(df.reset_index(drop=True))
    assert (out["predict"] == expected).all()
    assert (out["x"].to_numpy() == df["x"].to_numpy()).all()


def test_a_duplicated_index_is_handled_positionally(cls):
    df = features(10)
    df.index = [0] * 10
    out = batch_predict(cls, df)
    assert len(out) == 10 and list(out.index) == list(range(10))


def test_missing_columns_are_all_listed(cls):
    df = features().drop(columns=["x", "color"])
    with pytest.raises(PredictInputError) as e:
        batch_predict(cls, df)
    assert str(e.value) == "missing columns: ['x', 'color']"


def test_missing_columns_are_reported_for_an_empty_frame_too(cls):
    with pytest.raises(PredictInputError, match="missing columns"):
        batch_predict(cls, features().drop(columns=["x"]).iloc[:0])


def test_extra_columns_are_ignored_by_the_model_but_kept_in_the_output(cls):
    df = features()
    plain = batch_predict(cls, df)
    extra = df.assign(note="n", 番号=range(len(df)))
    out = batch_predict(cls, extra)
    assert list(out.columns) == ["predict", *PROBA, *extra.columns]
    pd.testing.assert_frame_equal(out[plain.columns], plain)
    assert list(out["番号"]) == list(range(len(df)))


def test_an_unseen_category_predicts_without_error(cls):
    df = features(10)
    df.loc[0, "color"] = "purple"
    df.loc[1, "color"] = None
    out = batch_predict(cls, df)
    assert len(out) == 10 and out["predict"].isin(LABELS).all()
    assert out.loc[0, "color"] == "purple"


def test_a_string_in_a_numeric_column_names_the_column_and_the_values(cls):
    df = features(10).astype({"x": object})
    df.loc[2, "x"] = "abc"
    df.loc[5, "x"] = "n/a"
    with pytest.raises(PredictInputError) as e:
        batch_predict(cls, df)
    message = str(e.value)
    assert "'x'" in message and "'abc'" in message and "'n/a'" in message


def test_at_most_three_offending_values_are_shown(cls):
    df = features(10).astype({"幅": object})
    df["幅"] = [f"bad{i}" for i in range(10)]
    with pytest.raises(PredictInputError) as e:
        batch_predict(cls, df)
    message = str(e.value)
    assert "'幅'" in message and "bad0" in message and "bad2" in message and "bad3" not in message


def test_numbers_written_as_text_and_missing_values_are_not_errors(cls):
    df = features(10).astype({"x": object})
    df["x"] = ["1.5", None, *["0.2"] * 8]
    assert len(batch_predict(cls, df)) == 10


def test_a_bad_value_in_a_later_chunk_fails_before_any_prediction(cls):
    df = features(30).astype({"x": object})
    df.loc[29, "x"] = "oops"
    with pytest.raises(PredictInputError, match="oops"):
        predict_chunks(cls, df, chunk_rows=7)


def test_include_columns_picks_and_orders_the_inputs(cls):
    df = features()
    out = batch_predict(cls, df, ["color", "x"])
    assert list(out.columns) == ["predict", *PROBA, "color", "x"]
    assert out["color"].tolist() == df["color"].tolist()


def test_no_input_columns_can_be_requested(cls):
    out = batch_predict(cls, features(), [])
    assert list(out.columns) == ["predict", *PROBA]


def test_unknown_include_columns_are_rejected(cls):
    with pytest.raises(PredictInputError) as e:
        batch_predict(cls, features(), ["x", "nope", "zzz"])
    assert str(e.value) == "unknown columns in include_columns: ['nope', 'zzz']"


def test_input_columns_that_collide_with_outputs_are_renamed(cls):
    df = features(10).assign(predict="mine", **{"p_良": 1, "input_predict": "taken"})
    out = batch_predict(cls, df)
    assert list(out.columns) == [
        "predict",
        *PROBA,
        "x",
        "幅",
        "color",
        "input_predict_2",
        "input_p_良",
        "input_predict",
    ]
    assert (out["input_predict_2"] == "mine").all()
    assert (out["input_predict"] == "taken").all()
    assert (out["input_p_良"] == 1).all()
    assert out["predict"].isin(LABELS).all()


def test_chunking_does_not_change_the_output(cls):
    df = features(53)
    df.index = np.arange(53)[::-1]
    whole = batch_predict(cls, df, chunk_rows=10_000)
    pieces = list(predict_chunks(cls, df, chunk_rows=7))
    assert [len(p) for p in pieces] == [7] * 7 + [4]
    pd.testing.assert_frame_equal(batch_predict(cls, df, chunk_rows=7), whole)
    pd.testing.assert_frame_equal(pd.concat(pieces, ignore_index=True), whole)


def test_an_empty_frame_gives_an_empty_frame_with_the_columns(cls):
    df = features().iloc[:0]
    out = batch_predict(cls, df)
    assert len(out) == 0 and list(out.columns) == ["predict", *PROBA, *df.columns]
    assert len(list(predict_chunks(cls, df))) == 1


def test_japanese_names_and_labels_survive(cls):
    out = batch_predict(cls, features(), ["幅"])
    assert list(out.columns)[:4] == ["predict", "p_悪", "p_普通", "p_良"]
    assert "幅" in out.columns and out["predict"].isin(LABELS).all()


def test_a_regression_model_gives_the_prediction_and_its_range(reg):
    df = features()
    out = batch_predict(reg, df)
    assert list(out.columns) == ["predict", "predict_lower", "predict_upper", *df.columns]
    assert out["predict"].dtype == float
    assert np.allclose(out["predict"], reg.predict(df))
    assert np.allclose(out["predict_upper"] - out["predict"], reg.half_width)
    assert np.allclose(out["predict"] - out["predict_lower"], reg.half_width)


def test_a_regression_model_without_a_range_gives_only_predict(reg):
    old = copy.copy(reg)
    del old.__dict__["half_width"]  # as unpickled from before the field
    df = features().assign(predict_lower=1.0)
    out = batch_predict(old, df)
    assert list(out.columns) == ["predict", *df.columns]  # its input column keeps its name
    pd.testing.assert_series_equal(out["predict"], batch_predict(reg, df)["predict"])


def test_an_input_column_named_like_a_range_column_is_renamed(reg):
    df = features().assign(predict_upper=1.0)
    out = batch_predict(reg, df)
    assert list(out.columns)[:3] == ["predict", "predict_lower", "predict_upper"]
    assert (out["input_predict_upper"] == 1.0).all()


def test_chunk_rows_must_be_positive(cls):
    with pytest.raises(ValueError, match="chunk_rows"):
        batch_predict(cls, features(), chunk_rows=0)


# --- blank strings count as missing numbers ----------------------------------


def test_blank_strings_in_a_numeric_column_count_as_missing(cls):
    df = features(10).astype({"x": object})
    blanks = df.copy()
    blanks.loc[[1, 4], "x"] = ""
    blanks.loc[[2, 5], "x"] = "   "
    missing = df.copy()
    missing.loc[[1, 2, 4, 5], "x"] = None
    out = batch_predict(cls, blanks, ["幅"])
    pd.testing.assert_frame_equal(out, batch_predict(cls, missing, ["幅"]))


def test_padded_numbers_pass_and_other_text_still_fails(cls):
    df = features(10).astype({"x": object})
    df.loc[0, "x"] = " 5 "
    df.loc[1, "x"] = "5"
    assert len(batch_predict(cls, df)) == 10
    df.loc[2, "x"] = "abc"
    df.loc[3, "x"] = ""
    with pytest.raises(PredictInputError) as e:
        batch_predict(cls, df)
    assert "'x'" in str(e.value) and "'abc'" in str(e.value) and "''" not in str(e.value)


def test_a_lone_surrogate_is_an_input_error_naming_the_column(cls):
    for column, value in (("color", "\ud800"), ("x", "\ud800")):
        df = features(10).astype({column: object})
        df.loc[3, column] = value
        with pytest.raises(PredictInputError) as e:
            batch_predict(cls, df)
        assert repr(column) in str(e.value)


# --- nullable integer input ---------------------------------------------------


def test_an_integer_input_column_passes_through_unchanged(cls):
    df = features(10).assign(id=pd.array([2**60 + 1, None, 2**60 + 3] * 3 + [5], dtype="Int64"))
    out = batch_predict(cls, df)
    assert out["id"].dtype == "Int64"
    assert out["id"].tolist() == df["id"].tolist()


def test_predictions_are_the_same_for_nullable_integer_and_float_input(cls):
    base = features(30)
    base["x"] = (base["x"] * 10).round()
    as_float = base.copy()
    as_float.loc[[3, 7], "x"] = None
    as_int = as_float.astype({"x": "Int64"})
    pd.testing.assert_frame_equal(
        batch_predict(cls, as_int, ["幅"]), batch_predict(cls, as_float, ["幅"])
    )


# --- contributions --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def bin_():
    return binary()


def added_columns(model) -> list[str]:
    """Every column that asking for contributions adds."""
    return [*batch.contribution_columns(model), *batch.reason_columns(model)]


def contributions_of(out: pd.DataFrame, model) -> pd.DataFrame:
    return out[batch.contribution_columns(model)]


def test_contribution_columns_name_each_model_column_then_the_bias(cls):
    assert batch.contribution_columns(cls) == [
        "contrib_x",
        "contrib_幅",
        "contrib_color",
        "contrib_bias",
    ]


def test_a_model_column_named_bias_keeps_the_bias_column_apart():
    model = SimpleNamespace(columns=["bias", "x", "contrib_bias_2"])
    assert batch.contribution_columns(model) == [
        "contrib_bias",
        "contrib_x",
        "contrib_contrib_bias_2",
        "contrib_bias_2",
    ]
    taken = SimpleNamespace(columns=["bias", "bias_2"])
    assert batch.contribution_columns(taken) == ["contrib_bias", "contrib_bias_2", "contrib_bias_3"]


@pytest.mark.parametrize("kind", ["binary", "multiclass", "regression"])
def test_contributions_sum_to_the_prediction(kind, cls, bin_, reg):
    model = {"binary": bin_, "multiclass": cls, "regression": reg}[kind]
    df = features(60).astype({"x": object})
    df.loc[2, "x"] = None
    df.loc[3, "color"] = "unseen"
    out = batch_predict(model, df, contributions=True)
    total = contributions_of(out, model).sum(axis=1).to_numpy()
    if kind == "regression":
        explained = out["predict"].to_numpy()
    elif kind == "binary":
        explained = out[f"p_{model.classes_[1]}"].to_numpy()
    else:
        explained = np.array([out.at[i, f"p_{label}"] for i, label in enumerate(out["predict"])])
    np.testing.assert_allclose(total, explained, atol=1e-5)
    assert np.abs(contributions_of(out, model).drop(columns="contrib_bias").to_numpy()).sum() > 0


def test_contribution_columns_come_after_the_predictions_and_before_the_inputs(cls, reg):
    df = features(10)
    out = batch_predict(cls, df, contributions=True)
    assert list(out.columns) == ["predict", *PROBA, *added_columns(cls), *df.columns]
    out = batch_predict(reg, df, ["color"], contributions=True)
    ranged = ["predict", "predict_lower", "predict_upper"]
    assert list(out.columns) == [*ranged, *added_columns(reg), "color"]
    assert all(out[c].dtype == float for c in batch.contribution_columns(reg))
    pd.testing.assert_frame_equal(
        out.drop(columns=added_columns(reg)), batch_predict(reg, df, ["color"])
    )


def test_colliding_input_columns_are_renamed(cls):
    df = features(10).assign(contrib_x="mine", contrib_bias=7, bias="b")
    out = batch_predict(cls, df, contributions=True)
    assert list(out.columns) == [
        "predict",
        *PROBA,
        *added_columns(cls),
        "x",
        "幅",
        "color",
        "input_contrib_x",
        "input_contrib_bias",
        "bias",
    ]
    assert (out["input_contrib_x"] == "mine").all() and (out["input_contrib_bias"] == 7).all()
    assert (out["bias"] == "b").all() and out["contrib_x"].dtype == float
    plain = batch_predict(cls, df)  # without contributions nothing is renamed
    assert list(plain.columns)[-3:] == ["contrib_x", "contrib_bias", "bias"]


def test_without_contributions_the_output_is_unchanged(cls):
    df = features(30)
    pd.testing.assert_frame_equal(
        batch_predict(cls, df, contributions=False), batch_predict(cls, df)
    )
    assert not [c for c in batch_predict(cls, df).columns if c.startswith("contrib_")]
    assert batch.included_columns(cls, ["contrib_x"]) == {"contrib_x": "contrib_x"}


def test_contributions_go_in_smaller_chunks(cls, monkeypatch):
    df = features(20)
    whole = batch_predict(cls, df, contributions=True)
    monkeypatch.setattr(batch, "CONTRIBUTION_CHUNK_ROWS", 6)
    pieces = list(predict_chunks(cls, df, contributions=True))
    assert [len(p) for p in pieces] == [6, 6, 6, 2]
    pd.testing.assert_frame_equal(pd.concat(pieces, ignore_index=True), whole)
    assert [len(p) for p in predict_chunks(cls, df, chunk_rows=4, contributions=True)] == [4] * 5
    assert [len(p) for p in predict_chunks(cls, df)] == [20]  # the plain chunk size is unchanged
    # rows x classes x columns stay within the explanations' cell cap; a linear member makes the
    # model wider than its features, and which members the time-bound search keeps varies
    width = explain._width(cls, len(cls.prep.sources))
    monkeypatch.setattr(explain, "CELLS", 3 * 3 * width)
    assert [len(p) for p in predict_chunks(cls, df, contributions=True)] == [3] * 6 + [2]


def test_a_model_too_wide_for_one_row_is_refused(cls, monkeypatch):
    monkeypatch.setattr(explain, "CELLS", 1)
    with pytest.raises(PredictInputError, match="too wide"):
        predict_chunks(cls, features(5), contributions=True)
    assert len(batch_predict(cls, features(5))) == 5


def test_contributions_are_limited_in_rows(cls, monkeypatch):
    assert batch.MAX_CONTRIBUTION_ROWS == 100_000 and batch.CONTRIBUTION_CHUNK_ROWS == 5_000
    with pytest.raises(PredictInputError) as e:
        batch.check_contribution_rows(100_001)
    assert str(e.value) == "contributions are limited to 100,000 rows"
    batch.check_contribution_rows(100_000)
    monkeypatch.setattr(batch, "MAX_CONTRIBUTION_ROWS", 10)
    assert len(batch_predict(cls, features(10), contributions=True)) == 10
    with pytest.raises(PredictInputError, match="limited to 10 rows"):
        predict_chunks(cls, features(11), contributions=True)
    assert len(batch_predict(cls, features(11))) == 11


def test_an_empty_frame_with_contributions_has_the_columns(cls):
    df = features().iloc[:0]
    out = batch_predict(cls, df, contributions=True)
    assert len(out) == 0
    assert list(out.columns) == ["predict", *PROBA, *added_columns(cls), *df.columns]


def test_columns_the_rows_to_predict_mostly_lack_are_reported(reg):
    df = features(40).assign(x=np.nan)
    notice = batch.emptier_notice(reg, df)
    assert notice["kind"] == "columns_emptier"
    assert [c["column"] for c in notice["columns"]] == ["x"]
    assert notice["columns"][0]["trained"] == 1.0 and notice["columns"][0]["now"] == 0.0
    assert "x (100% of the training rows, 0% here)" in notice["message"]


def test_no_notice_when_the_columns_are_as_filled_as_in_training(reg):
    assert batch.emptier_notice(reg, features(40)) is None


def test_no_notice_for_a_handful_of_rows_or_a_model_without_the_training_fill(reg):
    assert batch.emptier_notice(reg, features(5).assign(x=np.nan)) is None
    old = copy.copy(reg)
    old.prep = copy.copy(reg.prep)
    del old.prep.fill  # a model pickled before the fill was kept: the class default, nothing known
    assert batch.emptier_notice(old, features(40).assign(x=np.nan)) is None


def test_number_inputs_outside_the_training_range_are_reported(reg):
    df = features(40)
    df.loc[:9, "x"] = 50.0  # a quarter of the rows far above the training values of x
    notice = batch.outside_notice(reg, df)
    assert notice["kind"] == "inputs_outside"
    assert [c["column"] for c in notice["columns"]] == ["x"]
    assert notice["columns"][0]["share"] == 0.25
    assert "x (25% of the rows, trained on" in notice["message"]
    assert "extrapolates" in notice["message"]
    assert batch.outside_notice(reg, features(40)) is None  # within the range
    old = copy.copy(reg)
    old.prep = copy.copy(reg.prep)
    del old.prep.ranges  # a model pickled before the ranges were kept: nothing known
    assert batch.outside_notice(old, df) is None


def test_unseen_categories_in_a_batch_are_reported(reg):
    df = features(40)
    df.loc[:9, "color"] = "purple"
    notice = batch.unseen_notice(reg, df)
    assert notice["kind"] == "categories_unseen"
    assert notice["columns"] == [{"column": "color", "share": 0.25}]
    assert "color (25% of the rows)" in notice["message"]
    assert "purple" not in notice["message"]
    assert batch.unseen_notice(reg, features(40)) is None
    assert batch.unseen_notice(reg, df.head(5)) is None  # too few rows to speak of a share


def test_row_warnings_name_the_columns_and_the_problem(reg):
    df = features(3)
    df.loc[1, "color"] = "purple"
    df.loc[2, "x"] = 50.0
    assert batch.row_warnings(reg, df) == [
        [],
        [{"column": "color", "problem": "unseen_value"}],
        [{"column": "x", "problem": "outside_range"}],
    ]


def test_a_column_learned_as_thousands_separated_text_but_read_as_numbers_is_refused():
    model = thousands_text_regressor()
    text = features(10).assign(color=["1,200", "2,500", "13,000", *["2,500"] * 7])
    assert len(batch_predict(model, text)) == 10
    numbers = features(10).assign(color=[1200, 2500, 13000, *[2500] * 7])
    with pytest.raises(PredictInputError) as e:
        batch_predict(model, numbers)
    assert str(e.value) == (
        "column 'color' was learned as text with thousands separators, but "
        "the file now reads it as numbers: train the model again on the current upload"
    )


def test_a_column_learned_as_text_with_blanks_around_numbers_but_read_as_numbers_is_refused():
    model = padded_text_regressor()
    text = features(10).assign(color=[" 12", " NA", "7", *["7"] * 7])
    assert len(batch_predict(model, text)) == 10
    numbers = features(10).assign(color=[12.0, np.nan, 7.0, *[7.0] * 7])
    with pytest.raises(PredictInputError) as e:
        batch_predict(model, numbers)
    assert str(e.value) == (
        "column 'color' was learned as text with blanks around its numbers, but "
        "the file now reads it as numbers: train the model again on the current upload"
    )


def test_a_column_learned_as_text_with_question_marks_but_read_as_numbers_is_refused():
    model = question_text_regressor()
    text = features(10).assign(color=["12", "?", "7", *["7"] * 7])
    assert len(batch_predict(model, text)) == 10
    numbers = features(10).assign(color=[12.0, np.nan, 7.0, *[7.0] * 7])
    with pytest.raises(PredictInputError) as e:
        batch_predict(model, numbers)
    assert str(e.value) == (
        "column 'color' was learned as text with ? among its numbers, but the file now reads it "
        "as numbers: train the model again on the current upload"
    )
    whole = batch_predict(model, features(10).assign(color=[12, 7] * 5))  # no ? in this file
    as_text = batch_predict(model, features(10).assign(color=["12", "7"] * 5))
    pd.testing.assert_frame_equal(whole.drop(columns="color"), as_text.drop(columns="color"))
    with pytest.raises(PredictInputError, match="learned as text with \\?"):
        batch_predict(model, features(10).assign(color=[12.0, 7.0] * 5))  # 12.0 is not 12


def test_a_question_mark_in_a_numeric_column_is_a_missing_value(reg):
    df = features(10).astype({"x": object})
    df.loc[df.index[0], "x"] = "?"
    marked = batch_predict(reg, df)
    df.loc[df.index[0], "x"] = None
    pd.testing.assert_frame_equal(
        marked.drop(columns=df.columns), batch_predict(reg, df).drop(columns=df.columns)
    )


def test_a_numeric_column_given_thousands_separated_text_is_refused(reg):
    df = features(10).astype({"x": object})
    df["x"] = ["1,500", *["2,500"] * 9]
    with pytest.raises(PredictInputError) as e:
        batch_predict(reg, df)
    assert str(e.value) == (
        "column 'x' must hold numbers, but has values such as ['1,500', '2,500']"
    )


def test_the_reasons_are_the_largest_contributions_of_each_row(cls):
    df = features(30)
    out = batch_predict(cls, df, [], contributions=True)

    assert (
        list(out.columns)[-6:]
        == batch.reason_columns(cls)
        == [
            "reason_1",
            "reason_1_effect",
            "reason_2",
            "reason_2_effect",
            "reason_3",
            "reason_3_effect",
        ]
    )
    effects = contributions_of(out, cls).drop(columns="contrib_bias")
    for i in range(len(out)):
        largest = effects.iloc[i].abs().sort_values(ascending=False, kind="stable")[:3]
        assert [out[f"reason_{n}"][i] for n in (1, 2, 3)] == [
            name.removeprefix("contrib_") for name in largest.index
        ]
        for n in (1, 2, 3):
            assert out[f"reason_{n}_effect"][i] == effects[f"contrib_{out[f'reason_{n}'][i]}"][i]

    taken = batch.included_columns(cls, ["reason_1", "x"], contributions=True)
    assert taken == {"input_reason_1": "reason_1", "x": "x"}


def test_empty_text_in_a_row_is_missing_unless_the_training_rows_held_it(reg):
    rows = [{**features(1).iloc[0].to_dict(), "color": ""}]
    assert batch.instances_frame(reg, rows)["color"].isna().all()
    held = copy.copy(reg)
    held.prep = copy.copy(reg.prep)
    held.prep.categories = {**reg.prep.categories, "color": [*reg.prep.categories["color"], ""]}
    assert batch.instances_frame(held, rows)["color"].tolist() == [""]
