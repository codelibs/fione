import numpy as np
import pandas as pd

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
            side = "left" if value <= node["threshold"] else "right"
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
