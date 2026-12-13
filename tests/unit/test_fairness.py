import numpy as np
import pandas as pd
import pytest

from fione.modules.registry import ModuleContext, ModuleError, get_builtin
from fione.schema import validate_args


def run(df: pd.DataFrame, **params):
    module = get_builtin("fairness")
    out = module.run(df, validate_args(module.params, params), ModuleContext())
    return out.df.set_index("group"), out.notes[0]


def scored() -> pd.DataFrame:
    # 'a': 40 rows, 20 predicted yes, 20 truly yes (10 of them predicted yes)
    # 'b': 40 rows, 10 predicted yes, 20 truly yes (10 of them predicted yes)
    a = [("a", "yes", "yes")] * 10 + [("a", "yes", "no")] * 10
    a += [("a", "no", "yes")] * 10 + [("a", "no", "no")] * 10
    b = [("b", "yes", "yes")] * 10 + [("b", "no", "yes")] * 10 + [("b", "no", "no")] * 20
    return pd.DataFrame(a + b, columns=["sex", "predict", "label"])


def test_rates_and_ratio_of_each_group():
    result, note = run(scored(), group="sex", target="label", positive="yes")

    assert result["rows"].tolist() == [40, 40]
    assert result["selection_rate"].tolist() == [0.5, 0.25]
    assert result["ratio_to_highest"].tolist() == [1.0, 0.5]
    assert result["actual_rate"].tolist() == [0.5, 0.5]
    assert result["true_positive_rate"].tolist() == [0.5, 0.5]
    assert result["false_positive_rate"].tolist() == [0.5, 0.0]
    assert result["accuracy"].tolist() == [0.5, 0.75]
    assert not result["few_rows"].any()
    assert note["lowest_ratio"] == 0.5 and "group 'b' against 'a'" in note["message"]


def test_missing_groups_gaps_in_the_truth_and_small_groups():
    df = scored()
    df.loc[:4, "sex"] = None
    df.loc[40:49, "label"] = None  # ten of the true yes of 'b'
    result, note = run(df, group="sex", target="label", positive="yes")

    assert result.index.tolist() == ["(empty)", "a", "b"]
    assert result.loc["(empty)", "rows"] == 5 and result.loc["(empty)", "few_rows"]
    assert result.loc["b", "selection_rate"] == 0.25  # every row, the truth or not
    assert result.loc["b", "true_positive_rate"] == 0.0
    assert "under 30 rows" in note["message"]


@pytest.mark.parametrize(
    ("values", "positive"),
    [([1, 0], "1"), ([1.0, 0.0], "1"), ([True, False], "true"), (["1", "0"], "1")],
)
def test_the_class_is_read_as_the_column_holds_it(values, positive):
    df = pd.DataFrame({"g": ["a", "a", "b", "b"], "predict": values + values})
    result, _ = run(df, group="g", positive=positive)
    assert result["selection_rate"].tolist() == [0.5, 0.5]


def test_numbers_are_compared_without_a_class():
    df = pd.DataFrame(
        {"g": [1, 1, 2, 2], "predict": [2.0, 4.0, 10.0, 10.0], "y": [1.0, 3.0, 13.0, np.nan]}
    )
    result, note = run(df, group="g", target="y")

    assert result["mean_prediction"].tolist() == [3.0, 10.0]
    assert result["mean_actual"].tolist() == [2.0, 13.0]
    assert result["mean_error"].tolist() == [1.0, -3.0]
    assert result["rmse"].tolist() == [1.0, 3.0]
    assert "ratio_to_highest" not in result and note["message"] == "2 groups compared"


def test_no_ratio_without_two_groups_or_any_chosen_row():
    df = scored()
    result, note = run(df.assign(sex="a"), group="sex", positive="yes")
    assert result["ratio_to_highest"].isna().all() and "one group" in note["message"]

    none = df.assign(predict="no")
    result, note = run(none, group="sex", target="label", positive="yes")
    assert result["ratio_to_highest"].isna().all() and "no group" in note["message"]


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"group": "nope", "positive": "yes"}, "unknown columns"),
        ({"group": "sex", "positive": "maybe"}, "no row holds"),
        ({"group": "sex"}, "give 'positive'"),
        ({"group": "id", "positive": "yes"}, "101 groups"),
    ],
)
def test_what_cannot_be_compared_is_refused(params, message):
    df = scored()
    df["id"] = np.arange(len(df)) % 80
    if message == "101 groups":
        df = pd.concat([df, df], ignore_index=True)
        df["id"] = np.arange(len(df)) % 101
    with pytest.raises(ModuleError, match=message):
        run(df, **params)


def test_a_prediction_is_needed_on_every_row():
    df = scored()
    df.loc[0, "predict"] = None
    with pytest.raises(ModuleError, match="every row"):
        run(df, group="sex", positive="yes")


@pytest.mark.parametrize(
    ("predicted", "truth", "positive"),
    [
        ([1.0, 0.0], ["1", "0"], "1"),
        ([1, 0], ["1.0", "0.0"], "1"),
        ([True, False], [1, 0], "true"),
        ([True, False], [1, 0], "1"),
        ([True, False], ["True", "False"], "1.0"),
        ([2**53 + 1, 2**53], [2**53 + 1, 2**53], str(2**53 + 1)),
    ],
)
def test_predictions_and_truth_may_hold_a_class_differently(predicted, truth, positive):
    df = pd.DataFrame({"g": "a", "predict": predicted, "label": truth})
    result, _ = run(df, group="g", target="label", positive=positive)

    row = result.loc["a"]
    assert (row["selection_rate"], row["actual_rate"], row["accuracy"]) == (0.5, 0.5, 1.0)
    assert (row["true_positive_rate"], row["false_positive_rate"]) == (1.0, 0.0)


def test_a_group_named_like_the_missing_ones_stays_apart():
    df = pd.DataFrame({"g": ["(empty)", None, "(empty)", None], "predict": [1, 0, 1, 0]})
    result, _ = run(df, group="g", positive="1")
    assert result["selection_rate"].to_dict() == {"((empty))": 0.0, "(empty)": 1.0}


def test_equal_rates_and_infinite_predictions():
    df = pd.DataFrame({"g": ["a", "b"], "predict": [1.0, 1.0]})
    _, note = run(df, group="g", positive="1")
    assert "same rate" in note["message"] and note["lowest_ratio"] == 1.0
    with pytest.raises(ModuleError, match="finite number"):
        run(df.assign(predict=[1.0, np.inf]), group="g")


def test_classes_written_two_ways_are_pointed_at():
    df = scored()
    _, note = run(df, group="sex", target="label", positive="yes")
    assert "same way" not in note["message"]

    _, note = run(df.assign(label="Y"), group="sex", target="label", positive="yes")
    assert "Only one of 'predict' and 'label' holds 'yes'" in note["message"]
