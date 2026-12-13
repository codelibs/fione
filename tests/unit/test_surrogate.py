import numpy as np
import pandas as pd
import pytest

from fione.engine.surrogate import surrogate_tree


def rows(n: int = 600) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    return pd.DataFrame(
        {
            "age": rng.integers(20, 70, n),
            "city": rng.choice(["north", "south", "east"], n),
            "note": [f"text {i}" for i in range(n)],
            "when": pd.Timestamp("2026-01-01") + pd.to_timedelta(rng.integers(0, 90, n), "D"),
        }
    )


def leaf(node: dict, row: dict) -> dict:
    while "column" in node:
        value = row[node["column"]]
        if node["category"] is None:
            if value != value:
                side = "left" if node["gaps_left"] else "right"
            elif node["threshold"] is None:
                side = "right" if node["gaps_left"] else "left"
            else:
                side = "left" if value <= float(node["threshold"]) else "right"
        else:
            side = "right" if str(value) == node["category"] else "left"
        node = node[side]
    return node


def test_the_rule_the_model_follows_is_found():
    df = rows()
    predicted = pd.Series(np.where((df["age"] < 40) & (df["city"] == "north"), "buy", "no"))
    found = surrogate_tree(df, predicted, True)

    assert found["fidelity"] > 0.98 and found["rows"] == 600
    assert found["left_out"] == ["note", "when"]
    assert leaf(found["tree"], {"age": 25, "city": "north"})["value"] == "buy"
    assert leaf(found["tree"], {"age": 60, "city": "north"})["value"] == "no"
    assert leaf(found["tree"], {"age": 25, "city": "south"})["value"] == "no"


def test_numbers_report_how_much_the_rules_explain():
    df = rows()
    df.loc[::7, "age"] = np.nan
    found = surrogate_tree(df, pd.Series(np.where(df["age"] > 45, 10.0, 0.0)), False)
    assert found["fidelity"] > 0.9
    flat = surrogate_tree(df, pd.Series(np.zeros(len(df))), False)
    assert flat["fidelity"] is None and "column" not in flat["tree"]


def test_too_little_gives_no_rules():
    assert surrogate_tree(rows(10), pd.Series(["a"] * 10), True) is None
    assert surrogate_tree(rows()[["note"]], pd.Series(["a"] * 600), True) is None


@pytest.mark.parametrize(
    "values",
    [np.arange(2_123_000, 2_124_400, 2.5), 1_700_000_000 + np.arange(600) * 9973.0],
    ids=["prices", "seconds"],
)
def test_the_shown_threshold_parts_the_rows_as_the_model_does(values):
    df = pd.DataFrame({"x": values})
    predicted = pd.Series(np.where(values <= values[len(values) // 3], "low", "high"))
    found = surrogate_tree(df, predicted, True)

    assert "e" not in found["tree"]["threshold"]
    assert [leaf(found["tree"], {"x": v})["value"] for v in values] == list(predicted)


def test_a_split_on_gaps_is_said_as_such():
    df = pd.DataFrame({"x": np.tile([1.0, np.nan, 1.0], 100), "y": 1e39})
    found = surrogate_tree(df, pd.Series(np.where(df["x"].isna(), 5.0, 1.0)), False)

    assert found["tree"]["column"] == "x" and found["tree"]["threshold"] is None
    assert leaf(found["tree"], {"x": np.nan})["value"] == 5.0
    assert leaf(found["tree"], {"x": 1.0})["value"] == 1.0
