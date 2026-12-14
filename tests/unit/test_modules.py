import datetime
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from sklearn.ensemble import IsolationForest

from fione import db
from fione.auth import service as auth
from fione.auth.roles import ProjectAccess, Role
from fione.jobs import store
from fione.modules import expression, frame_ops, registry, service, unsupervised
from fione.modules.registry import ModuleContext, ModuleError, get_builtin, validate_output
from fione.projects import ingest
from fione.projects import service as projects
from fione.projects.service import DatasetNotFound, DatasetType, ProjectNotFound
from fione.schema import check_schema, validate_args
from fione.storage import LocalStorage

SRC = Path(registry.__file__).resolve().parent


def run_op(op, df, params=None, other=None, state=None):
    """Run a built-in the way the handler does: validated params, checked output."""
    module = get_builtin(op)
    out = module.run(
        df.copy(), validate_args(module.params, params or {}), ModuleContext(other, state)
    )
    return validate_output(out.df), out.state


def frame():
    return pd.DataFrame(
        {
            "id": [1, 2, 3, 4, 5],
            "x": [3.5, 1.2, np.nan, 4.8, 2.0],
            "名前": ["a", "b", "c", "d", "e"],
            "g": ["u", "v", "u", "v", "u"],
        }
    )


def expect(**columns):
    return pd.DataFrame(columns)


def assert_same(actual, expected):
    pd.testing.assert_frame_equal(
        actual.reset_index(drop=True), expected, check_dtype=False, check_column_type=False
    )


def test_the_built_in_ids_and_kinds():
    modules = registry.builtin_modules()
    ids = [m.id for m in modules]
    frame_ops = (
        "calc cbind concat cor cslice fairness fillna floor group join lag pivot rank rbind rename"
        " replace rolling rslice"
        " sort split tokenize unpivot cooccurrence term_frequency uplift_curve forecast_rows"
    )
    assert ids == sorted(frame_ops.split()) + [
        "gmm_predict",
        "gmm_train",
        "impute_predict",
        "impute_train",
        "isolation_predict",
        "isolation_train",
        "kmeans_predict",
        "kmeans_train",
        "lowrank_predict",
        "lowrank_train",
        "topics_predict",
        "topics_train",
        "uplift_predict",
        "uplift_train",
    ]
    assert {m.id: m.kind for m in modules if m.id.endswith(("_train", "_predict"))} == {
        "gmm_train": "train",
        "gmm_predict": "predict",
        "impute_train": "train",
        "impute_predict": "predict",
        "isolation_train": "train",
        "isolation_predict": "predict",
        "kmeans_train": "train",
        "kmeans_predict": "predict",
        "lowrank_train": "train",
        "lowrank_predict": "predict",
        "topics_train": "train",
        "topics_predict": "predict",
        "uplift_train": "train",
        "uplift_predict": "predict",
    }
    assert all(m.kind == "frame" for m in modules if "_" not in m.id)
    for m in modules:
        assert registry.MODULE_ID.fullmatch(m.id)
        check_schema(m.params)


# --- frame operations ----------------------------------------------------------------------

OTHER_COLS = pd.DataFrame({"y": [10, 20, 30, 40, 50], "x": [0, 0, 0, 0, 0]})
OTHER_ROW = pd.DataFrame({"id": [6], "x": [0.5], "名前": ["f"], "g": ["u"]})
SPLIT_ORDER = np.random.default_rng(0).permutation(10)

CASES = [
    # frame_cbind.py: df.cbind(other); a repeated name gets the ingest suffix instead of failing
    (
        "cbind",
        {"other_dataset_id": 1},
        OTHER_COLS,
        frame(),
        frame().assign(y=[10, 20, 30, 40, 50], x_2=[0, 0, 0, 0, 0]),
    ),
    # frame_rbind.py: df.rbind(other)
    (
        "rbind",
        {"other_dataset_id": 1},
        OTHER_ROW,
        frame(),
        pd.concat([frame(), OTHER_ROW], ignore_index=True),
    ),
    # axis=1 (the default): column-wise
    (
        "concat",
        {"other_dataset_id": 1},
        OTHER_COLS,
        frame(),
        frame().assign(y=[10, 20, 30, 40, 50], x_2=[0, 0, 0, 0, 0]),
    ),
    # frame_concat.py, axis=0: row-wise, columns that only one side has are filled with gaps
    (
        "concat",
        {"other_dataset_id": 1, "axis": 0},
        expect(id=[6], z=["new"]),
        frame(),
        pd.concat([frame(), expect(id=[6], z=["new"])], ignore_index=True),
    ),
    # frame_cslice.py: the listed columns, in the listed order; none listed keeps all
    (
        "cslice",
        {"columns": ["名前", "id"]},
        None,
        frame(),
        expect(名前=list("abcde"), id=[1, 2, 3, 4, 5]),
    ),
    ("cslice", {}, None, frame(), frame()),
    # frame_fillna.py: forward fill down the columns, at most maxlen gaps in a row
    (
        "fillna",
        {"method": "forward"},
        None,
        expect(a=[1.0, np.nan, np.nan, 4.0], b=[np.nan, 2.0, np.nan, np.nan]),
        expect(a=[1.0, 1.0, np.nan, 4.0], b=[np.nan, 2.0, 2.0, np.nan]),
    ),
    (
        "fillna",
        {"method": "forward", "maxlen": 2},
        None,
        expect(a=[1.0, np.nan, np.nan, 4.0]),
        expect(a=[1.0, 1.0, 1.0, 4.0]),
    ),
    (
        "fillna",
        {"method": "backward", "maxlen": 2},
        None,
        expect(a=[1.0, np.nan, np.nan, 4.0]),
        expect(a=[1.0, 4.0, 4.0, 4.0]),
    ),
    # axis=1: along the rows
    (
        "fillna",
        {"method": "forward", "axis": 1},
        None,
        expect(a=[1.0, 2.0], b=[np.nan, np.nan], c=[3.0, np.nan]),
        expect(a=[1.0, 2.0], b=[1.0, 2.0], c=[3.0, np.nan]),
    ),
    # floor of the listed columns only
    ("floor", {"columns": ["x"]}, None, frame(), expect(x=[3.0, 1.0, np.nan, 4.0, 2.0])),
    (
        "floor",
        {},
        None,
        expect(a=[1.5, -0.5], b=[2, 3]),
        expect(a=[1.0, -1.0], b=[2.0, 3.0]),
    ),
    # frame_pivot.py: first occurrence per (index, column); columns named after the values
    (
        "pivot",
        {"index": "k", "column": "c", "value": "v"},
        None,
        expect(k=[1, 1, 2, 2, 2], c=["a", "b", "a", "b", "a"], v=[10, 20, 30, 40, 99]),
        expect(k=[1, 2], a=[10, 30], b=[20, 40]),
    ),
    (
        "pivot",
        {"index": "k", "column": "c", "value": "v"},
        None,
        expect(k=[1, 2], c=[7, 8], v=[1.0, 2.0]),
        expect(k=[1, 2], **{"7": [1.0, np.nan], "8": [np.nan, 2.0]}),
    ),
    # a whole number stored as a decimal (calc gives decimals) names its column like the integer
    (
        "pivot",
        {"index": "k", "column": "c", "value": "v"},
        None,
        expect(k=[1, 2], c=[1104.0, 1105.0], v=[1.0, 2.0]),
        expect(k=[1, 2], **{"1104": [1.0, np.nan], "1105": [np.nan, 2.0]}),
    ),
    # a column of other decimals keeps them in its names
    (
        "pivot",
        {"index": "k", "column": "c", "value": "v"},
        None,
        expect(k=[1, 2], c=[0.5, 1104.0], v=[1.0, 2.0]),
        expect(k=[1, 2], **{"0.5": [1.0, np.nan], "1104.0": [np.nan, 2.0]}),
    ),
    # unpivot: the kept columns repeat once per unpivoted column, in column order
    (
        "unpivot",
        {"keep": ["id"], "name": "day", "value": "sales"},
        None,
        expect(id=["a", "b"], d1=[1, 2], d2=[3, 4]),
        expect(id=["a", "b", "a", "b"], day=["d1", "d1", "d2", "d2"], sales=[1, 2, 3, 4]),
    ),
    (
        "unpivot",
        {"keep": ["id"], "columns": ["d2"]},
        None,
        expect(id=["a", "b"], d1=[1, 2], d2=[3, 4]),
        expect(id=["a", "b"], variable=["d2", "d2"], value=[3, 4]),
    ),
    # frame_replace.py: set the column where the row conditions hold; the value takes the type
    (
        "replace",
        {"column": "x", "row_conditions": "id >= 4", "value": "9.5"},
        None,
        frame(),
        frame().assign(x=[3.5, 1.2, np.nan, 9.5, 9.5]),
    ),
    (
        "replace",
        {"column": "名前", "value": "z"},
        None,
        frame(),
        frame().assign(名前=["z"] * 5),
    ),
    # '&' is AND, and binds tighter than '|'
    (
        "replace",
        {"column": "名前", "row_conditions": "g == u & id < 3 | id == 5", "value": "hit"},
        None,
        frame(),
        frame().assign(名前=["hit", "b", "c", "d", "hit"]),
    ),
    # frame_rslice.py: the rows where the conditions hold
    (
        "rslice",
        {"row_conditions": "id > 2 & g == u"},
        None,
        frame(),
        frame().iloc[[2, 4]],
    ),
    ("rslice", {"row_conditions": "id == 1 | id == 5"}, None, frame(), frame().iloc[[0, 4]]),
    ("rslice", {"row_conditions": "x >= 3.5"}, None, frame(), frame().iloc[[0, 3]]),
    ("rslice", {"row_conditions": "名前 != a"}, None, frame(), frame().iloc[1:]),
    ("rslice", {"row_conditions": "x is not empty"}, None, frame(), frame().drop(index=2)),
    ("rslice", {"row_conditions": "x is empty"}, None, frame(), frame().iloc[[2]]),
    ("rslice", {"row_conditions": "x is empty | id == 1"}, None, frame(), frame().iloc[[0, 2]]),
    ("rslice", {"row_conditions": "x is not empty & g == u"}, None, frame(), frame().iloc[[0, 4]]),
    ("rslice", {}, None, frame(), frame()),
    # frame_sort.py: by one column; gaps last
    ("sort", {"column": "x", "ascending": False}, None, frame(), frame().iloc[[3, 0, 4, 1, 2]]),
    ("sort", {"column": "x"}, None, frame(), frame().iloc[[1, 4, 0, 3, 2]]),
    # frame_split.py: seeded split in the train/valid/test ratios; a part is one output
    (
        "split",
        {"part": "train", "seed": 0},
        None,
        pd.DataFrame({"i": range(10)}),
        expect(i=sorted(SPLIT_ORDER[:7])),
    ),
    (
        "split",
        {"part": "valid", "seed": 0},
        None,
        pd.DataFrame({"i": range(10)}),
        expect(i=sorted(SPLIT_ORDER[7:8])),
    ),
    (
        "split",
        {"part": "test", "seed": 0},
        None,
        pd.DataFrame({"i": range(10)}),
        expect(i=sorted(SPLIT_ORDER[8:])),
    ),
    # nothing set aside: the whole frame is the training part
    (
        "split",
        {"train_ratio": 100, "valid_ratio": 0, "test_ratio": 0},
        None,
        frame(),
        frame(),
    ),
    # frame_tokenize.py: one token per row, a gap after each document; empty tokens dropped
    (
        "tokenize",
        {"target_column": "t"},
        None,
        expect(t=["Hello, World", "a b", None, ""]),
        expect(t=["Hello", "World", None, "a", "b", None, None, None]),
    ),
    (
        "tokenize",
        {"target_column": "t", "lower_case": True, "min_word_len": 2},
        None,
        expect(t=["Hello, World", "a b"]),
        expect(t=["hello", "world", None, None]),
    ),
    (
        "tokenize",
        {"target_column": "t", "use_stop_words": True},
        None,
        expect(t=["the cat, and a dog"]),
        expect(t=["cat", "dog", None]),
    ),
    (
        "tokenize",
        {"target_column": "文"},
        None,
        expect(文=["猫 は 可愛い"]),
        expect(文=["猫", "は", "可愛い", None]),
    ),
]
CASE_IDS = [f"{c[0]}-{i}" for i, c in enumerate(CASES)]


@pytest.mark.parametrize(("op", "params", "other", "df", "expected"), CASES, ids=CASE_IDS)
def test_frame_ops(op, params, other, df, expected):
    out, state = run_op(op, df, params, other=other)
    assert state is None
    assert_same(out, expected.reset_index(drop=True))
    assert list(out.columns) == list(expected.columns)


def test_concat_of_rows_names_the_columns_one_side_only_has():
    module = get_builtin("concat")
    params = validate_args(module.params, {"other_dataset_id": 1, "axis": 0})
    old = pd.DataFrame({"Country": ["a", "b"], "Total score": [7.1, 6.2], "year": [2015] * 2})
    new = pd.DataFrame({"Country": ["a"], "Score": [7.0], "year": [2019]})
    out = module.run(old, params, ModuleContext(new, None))
    assert out.df["Score"].isna().sum() == 2 and out.df["Total score"].isna().sum() == 1
    (note,) = out.notes
    assert note["message"] == (
        "2 columns are filled on one side only (only this dataset has Total score; only the"
        " other dataset has Score); the other side's rows leave them empty. If two columns hold"
        " the same thing under different names, give them one name with Rename columns before"
        " stacking."
    )
    assert (note["kind"], note["columns_this"], note["columns_other"]) == (
        "concat_one_side", ["Total score"], ["Score"]
    )  # fmt: skip
    wide = pd.DataFrame({f"c{i}": [1] for i in range(12)})
    (note,) = module.run(old, params, ModuleContext(wide, None)).notes
    assert "c9 and 2 more);" in note["message"] and note["columns_one_side"] == 15
    assert module.run(old, params, ModuleContext(old.iloc[:1], None)).notes == ()
    side = validate_args(module.params, {"other_dataset_id": 1})
    out = module.run(old, side, ModuleContext(pd.DataFrame({"Score": [7.0, 6.0]}), None))
    assert out.notes == ()  # side by side: every row has every column


def test_rename_gives_columns_new_names_and_can_swap_two():
    df = pd.DataFrame({"Total score": [7.1], "Country or region": ["a"], "year": [2019]})
    out, _ = run_op(
        "rename",
        df,
        {"columns": ["Total score", "Country or region"], "names": ["Score", "Country "]},
    )
    assert list(out.columns) == ["Score", "Country", "year"]
    assert out.iloc[0].tolist() == [7.1, "a", 2019]
    swapped, _ = run_op(
        "rename", df, {"columns": ["year", "Total score"], "names": ["Total score", "year"]}
    )
    assert list(swapped.columns) == ["year", "Country or region", "Total score"]
    assert swapped["year"].tolist() == [7.1]


def test_rename_lets_files_with_changed_names_stack_and_new_rows_combine():
    old = pd.DataFrame({"Total score": [7.1, 6.2], "year": [2015, 2015]})
    new = pd.DataFrame({"Score": [7.0], "year": [2019]})
    renamed, _ = run_op("rename", old, {"columns": ["Total score"], "names": ["Score"]})
    module = get_builtin("concat")
    params = validate_args(module.params, {"other_dataset_id": 1, "axis": 0})
    stacked = module.run(renamed, params, ModuleContext(new, None))
    assert list(stacked.df.columns) == ["Score", "year"] and stacked.notes == ()
    assert stacked.df["Score"].tolist() == [7.1, 6.2, 7.0]
    # a mirrored copy: computed under a new name, the original dropped, the name given back
    games = pd.DataFrame({"diff": [3, -2], "won": [1, 0]})
    mirrored, _ = run_op("calc", games, {"name": "n_diff", "expression": "-diff"})
    mirrored, _ = run_op("cslice", mirrored, {"columns": ["n_diff", "won"]})
    mirrored, _ = run_op("rename", mirrored, {"columns": ["n_diff"], "names": ["diff"]})
    both, _ = run_op("rbind", games, {"other_dataset_id": 1}, other=mirrored)
    assert both["diff"].tolist() == [3, -2, -3, 2]


@pytest.mark.parametrize(
    ("columns", "names", "message"),
    [
        (["year"], [], "as many new names"),
        ([], [], "as many new names"),
        (["nope"], ["x"], "unknown columns"),
        (["year", "year"], ["a", "b"], "renamed once"),
        (["year"], [" "], "cannot be empty"),
        (["year", "Total score"], ["x", "x"], "differ from each other"),
        (["year"], ["Total score"], "already have the names ['Total score']"),
    ],
)
def test_rename_refuses_names_that_do_not_fit(columns, names, message):
    df = pd.DataFrame({"Total score": [7.1], "year": [2019]})
    with pytest.raises(ModuleError, match=re.escape(message)):
        run_op("rename", df, {"columns": columns, "names": names})


def test_cor_pearson_and_spearman():
    df = expect(a=[1.0, 2, 3, 4, 5], b=[1.0, 8, 27, 64, 125], c=[5.0, 4, 3, 2, 1])
    # frame_cor.py: the correlation matrix of the columns, in their order, without labels
    pearson, _ = run_op("cor", df)
    assert list(pearson.columns) == ["a", "b", "c"]
    assert np.allclose(pearson.to_numpy(), np.corrcoef(df.to_numpy().T))
    spearman, _ = run_op("cor", df, {"method": "spearman", "columns": ["a", "b"]})
    assert np.allclose(spearman.to_numpy(), [[1, 1], [1, 1]])


def test_cor_missing_value_handling():
    # With the defaults a column with a gap comes out as NaN.
    df = expect(a=[1.0, 2, 3, 4, np.nan], b=[2.0, 4, 6, 8, 10], c=[5.0, 4, 3, 2, 1])
    default, _ = run_op("cor", df)
    assert default.loc[0].isna().tolist() == [True, True, True]  # a is unknown against all
    assert default.loc[:, "a"].isna().all()
    assert default.loc[1, "c"] == pytest.approx(-1.0) and default.loc[1, "b"] == pytest.approx(1.0)
    removed, _ = run_op("cor", df, {"na_rm": True})  # incomplete rows dropped first
    assert not removed.isna().to_numpy().any()
    assert removed.loc[0, "b"] == pytest.approx(1.0) and removed.loc[0, "c"] == pytest.approx(-1.0)
    # an explicit `use` wins over na_rm
    assert run_op("cor", df, {"use": "everything", "na_rm": True})[0].loc[0].isna().all()
    assert not run_op("cor", df, {"use": "complete.obs"})[0].isna().to_numpy().any()
    with pytest.raises(ModuleError, match="missing values"):
        run_op("cor", df, {"use": "all.obs"})


def test_split_parts_cover_the_frame_exactly_once():
    df = pd.DataFrame({"i": range(50)})
    parts = [
        run_op(
            "split",
            df,
            {"part": p, "seed": 7, "train_ratio": 60, "valid_ratio": 20, "test_ratio": 20},
        )[0]["i"]
        for p in ("train", "valid", "test")
    ]
    assert [len(p) for p in parts] == [30, 10, 10]
    assert sorted(pd.concat(parts)) == list(range(50))
    assert all(list(p) == sorted(p) for p in parts)  # source order kept inside a part


def test_join_adds_the_columns_of_the_row_with_the_same_key():
    df = pd.DataFrame({"id": [3, 1, 2, 9], "x": [1.0, 2.0, 3.0, 4.0]})
    other = pd.DataFrame({"id": [1, 2, 3], "x": ["a", "b", "c"], "n": [10, 20, 30]})
    out, _ = run_op("join", df, {"other_dataset_id": 1, "key": "id"}, other=other)
    assert list(out.columns) == ["id", "x", "x_2", "n"]
    assert list(out["x_2"].fillna("-")) == ["c", "a", "b", "-"]  # every row stays, in its order
    assert list(out["n"].fillna(-1)) == [30, 10, 20, -1]


def test_join_notes_name_the_most_frequent_unmatched_keys_of_one_or_two_columns():
    names = ["Russia"] * 5 + ["South Korea"] * 4 + ["Laos", "Iran", "Egypt", "Syria", "Peru"]
    df = pd.DataFrame({"country": names + ["Japan"], "year": [2015] * 14 + [2016]})
    other = pd.DataFrame({"country": ["Japan", "Peru"], "year": [2016, 2015], "gdp": [1.0, 2.0]})
    module = get_builtin("join")

    def note(frame, params):
        params = validate_args(module.params, {"other_dataset_id": 1, **params})
        (found,) = module.run(frame, params, ModuleContext(other, None)).notes
        return found

    one = note(df, {"key": "country"})
    assert one["message"].endswith(
        "Their keys: Russia (5), South Korea (4), Laos (1), Iran (1), Egypt (1) and 1 more."
    )
    assert one["keys"] == [
        {
            "columns": ["country"],
            "values": 6,
            "named": [
                {"value": "Russia", "rows": 5},
                {"value": "South Korea", "rows": 4},
                {"value": "Laos", "rows": 1},
                {"value": "Iran", "rows": 1},
                {"value": "Egypt", "rows": 1},
            ],
        }
    ]
    # Two key columns: a name the other dataset lacks is counted over its years, not per year;
    # a year stored as a float is shown as a whole number.
    yearly = pd.concat([df.assign(year=float(y)) for y in (2015, 2016)], ignore_index=True)
    two = note(yearly, {"keys": ["country", "year"]})
    assert two["rows_unmatched"] == 28  # all but Japan 2016 and Peru 2015
    assert two["message"].endswith(
        "Values of 'country' the other dataset does not have: Russia (10), South Korea (8),"
        " Laos (2), Iran (2), Egypt (2) and 1 more."
    )
    assert [k["columns"] for k in two["keys"]] == [["country"]]  # every year is there
    # Only the combination is missing: the combinations are named.
    pairs = note(df[df["country"].isin(["Peru", "Japan"])].assign(year=[2016.0, 2015.0]),
                 {"keys": ["country", "year"]})  # fmt: skip
    assert "Their keys: Peru, 2016 (1), Japan, 2015 (1). Check" in pairs["message"]


def test_join_note_counts_keys_before_shortening_them():
    long = "x" * 45
    df = pd.DataFrame({"code": [long + "a", long + "b", long + "b"]})
    module = get_builtin("join")
    params = validate_args(module.params, {"other_dataset_id": 1, "key": "code"})
    (found,) = module.run(df, params, ModuleContext(pd.DataFrame({"code": ["y"]}), None)).notes
    assert found["keys"][0]["values"] == 2
    assert [k["rows"] for k in found["keys"][0]["named"]] == [2, 1]
    assert found["keys"][0]["named"][0]["value"] == "x" * 40


def test_join_notes_the_rows_without_a_match_and_asks_to_check_the_keys_when_none_match():
    df = pd.DataFrame({"id": ["a", "b", "c"]})
    some = get_builtin("join").run(
        df,
        validate_args(get_builtin("join").params, {"other_dataset_id": 1, "key": "id"}),
        ModuleContext(pd.DataFrame({"id": ["a", "b"], "v": [1, 2]}), None),
    )
    assert some.notes == (
        {
            "message": "1 of 3 rows (33.3%) have no row with the same key in the other dataset; "
            "their new columns are empty. Their keys: c (1).",
            "kind": "join_unmatched",
            "rows_unmatched": 1,
            "rows": 3,
            "keys": [{"columns": ["id"], "values": 1, "named": [{"value": "c", "rows": 1}]}],
        },
    )
    none = get_builtin("join").run(
        df,
        validate_args(get_builtin("join").params, {"other_dataset_id": 1, "key": "id"}),
        ModuleContext(pd.DataFrame({"id": ["x"], "v": [1]}), None),
    )
    assert "3 of 3 rows (100.0%)" in none.notes[0]["message"]
    assert "Check that the key columns hold the same kind of values" in none.notes[0]["message"]
    full = get_builtin("join").run(
        df,
        validate_args(get_builtin("join").params, {"other_dataset_id": 1, "key": "id"}),
        ModuleContext(pd.DataFrame({"id": ["a", "b", "c"], "v": [1, 2, 3]}), None),
    )
    assert full.notes == ()


def test_join_by_keys_with_other_names_and_missing_keys():
    df = pd.DataFrame({"user": ["a", "b", None], "id": [1, 2, 3]})
    other = pd.DataFrame({"name": ["a", "b", None], "v": [1, 2, 3]})
    out, _ = run_op("join", df, {"other_dataset_id": 1, "key": "user", "other_key": "name"}, other)
    assert list(out.columns) == ["user", "id", "v"]
    assert list(out["v"].fillna(-1)) == [1, 2, -1]  # a missing key matches nothing


def test_join_summarizes_a_table_with_many_rows_per_key():
    df = pd.DataFrame({"id": [1, 2, 3]})
    other = pd.DataFrame(
        {"id": [1, 1, 2], "amount": [10.0, 30.0, 5.0], "kind": ["a", "b", "a"], "n": [1, 2, 3]}
    )
    out, _ = run_op("join", df, {"other_dataset_id": 1, "key": "id", "summarize": True}, other)
    assert list(out.columns) == [
        "id",
        "rows",
        *[f"{c}_{how}" for c in ("amount", "n") for how in ("mean", "min", "max", "sum")],
        "kind_nunique",
        "kind_a",
        "kind_b",
    ]
    assert list(out["rows"].fillna(0)) == [2, 1, 0]
    assert list(out["amount_mean"].fillna(-1)) == [20.0, 5.0, -1]
    assert list(out["amount_sum"].fillna(-1)) == [40.0, 5.0, -1]
    assert list(out["kind_nunique"].fillna(-1)) == [2, 1, -1]
    # the rows with each value; a key without rows in the other dataset gets none
    assert list(out["kind_a"].fillna(-1)) == [1, 1, -1]
    assert list(out["kind_b"].fillna(-1)) == [1, 0, -1]


def _join_with_notes(df, params, other):
    module = get_builtin("join")
    out = module.run(df.copy(), validate_args(module.params, params), ModuleContext(other, None))
    return validate_output(out.df), out.notes


def test_join_counts_the_values_of_a_text_column_of_few_values_only(monkeypatch):
    df = pd.DataFrame({"id": [1, 2]})
    other = pd.DataFrame(
        {
            "id": [1, 1, 1, 2],
            "kind": ["a", "a", None, "b"],
            "code": ["x1", "x2", "x3", "x4"],
            "v": [1.0, 2.0, 3.0, 4.0],
        }
    )
    monkeypatch.setattr(frame_ops, "_COUNT_VALUES", 3)
    out, notes = _join_with_notes(
        df, {"other_dataset_id": 1, "key": "id", "summarize": True}, other
    )
    # code has 4 values, over the 3 counted: its number of different values only; kind has one
    # value for each key, which the summary gives too
    assert [c for c in out.columns if c.startswith(("kind", "code"))] == [
        "kind",
        "kind_nunique",
        "code_nunique",
        "kind_a",
        "kind_b",
    ]
    assert list(out["kind_a"]) == [2, 0] and list(out["kind_b"]) == [0, 1]  # empty not counted
    # a key whose rows leave the column empty has 0 of each value; a date is not counted
    dated = pd.DataFrame(
        {
            "id": [1, 1, 2],
            "kind": ["a", "b", None],
            "day": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-01"]),
        }
    )
    out, _ = _join_with_notes(df, {"other_dataset_id": 1, "key": "id", "summarize": True}, dated)
    assert list(out["kind_a"]) == [1, 0] and list(out["kind_b"]) == [1, 0]
    assert not [c for c in out.columns if c.startswith("day_2024")]
    assert notes == ()
    # stats without counts: none
    params = {"other_dataset_id": 1, "key": "id", "summarize": True, "stats": "mean"}
    out, _ = run_op("join", df, params, other)
    assert list(out.columns) == ["id", "rows", "v_mean", "kind", "kind_nunique", "code_nunique"]
    # counts alone: no statistics of the numbers
    out, _ = run_op("join", df, {**params, "stats": "counts"}, other)
    assert list(out.columns) == [
        "id",
        "rows",
        "kind",
        "kind_nunique",
        "code_nunique",
        "kind_a",
        "kind_b",
    ]


def test_join_leaves_the_counts_out_with_a_note_when_they_would_pass_the_cell_cap(monkeypatch):
    df = pd.DataFrame({"id": [1, 2]})
    other = pd.DataFrame({"id": [1, 1, 2], "kind": ["a", "b", "c"], "v": [1.0, 2.0, 3.0]})
    # 2 rows x (1 + rows + 4 v stats + kind_nunique) = 14 cells fit, + 3 counts = 20 do not
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 16)
    out, notes = _join_with_notes(
        df, {"other_dataset_id": 1, "key": "id", "summarize": True}, other
    )
    assert "kind_a" not in out.columns and "kind_nunique" in out.columns
    assert [n["kind"] for n in notes] == ["join_counts_left_out"]


def test_join_counts_the_values_found_with_the_most_keys_of_a_column_of_many(monkeypatch):
    df = pd.DataFrame({"id": [1, 2, 3, 4]})
    other = pd.DataFrame(
        {
            "id": [1, 1, 1, 2, 2, 3, 3, 4],
            "app": ["a", "a", "b", "a", "c", "c", "b", "d"],
        }
    )
    monkeypatch.setattr(frame_ops, "_COUNT_VALUES", 2)
    params = {"other_dataset_id": 1, "key": "id", "summarize": True, "stats": "counts"}
    out, _ = run_op("join", df, params, other)
    # a, b and c are each found with 2 or 3 keys; a (3 keys) and of b and c (2), b, first as text.
    # d, found with one key, would never be counted
    assert [c for c in out.columns if c.startswith("app_")] == ["app_nunique", "app_a", "app_b"]
    assert list(out["app_a"]) == [2, 1, 0, 0] and list(out["app_b"]) == [1, 0, 1, 0]


def test_join_summarizes_a_whole_number_named_like_an_id_as_values(monkeypatch):
    monkeypatch.setattr(frame_ops, "_COUNT_VALUES", 3)
    df = pd.DataFrame({"user": [1, 2, 3]})
    other = pd.DataFrame(
        {
            "user": [1, 1, 2, 2, 3],
            "product_id": [7, 8, 7, 7, 9],
            "row_id": [1, 2, 3, 4, 5],  # more than 3 values, each with one key: none counted
            "n": [1, 2, 3, 4, 5],
        }
    )
    params = {"other_dataset_id": 1, "key": "user", "summarize": True, "stats": "max,counts"}
    out, _ = run_op("join", df, params, other)
    # the largest app id means nothing: its different values and the rows of each instead
    assert list(out.columns) == [
        "user",
        "rows",
        "n_max",
        "product_id_nunique",
        "row_id_nunique",
        "product_id_7",
        "product_id_8",
        "product_id_9",
    ]
    assert list(out["product_id_7"]) == [1, 2, 0] and list(out["product_id_nunique"]) == [2, 1, 1]


def test_a_summary_of_a_table_not_shared_takes_its_columns_from_the_parameters(monkeypatch):
    # rows summarized apart (the training rows, then the rows to predict) must get the same
    # columns: what depends on the values is the join's alone, whose other table is one
    monkeypatch.setattr(frame_ops, "_COUNT_VALUES", 2)
    other = pd.DataFrame(
        {
            "k": [1, 1, 2, 3],
            "product_id": [7, 8, 7, 9],
            "city": ["a", "a", "b", "c"],
            "kind": "x y x z".split(),
        }
    )
    shared = frame_ops._summary(other, ["k"], ["max", "counts"], shared=True)
    apart = frame_ops._summary(other, ["k"], ["max", "counts"])
    assert {"product_id_7", "city", "kind_x"} <= set(shared.columns)
    assert "product_id_max" not in shared.columns
    assert list(apart.columns) == ["k", "rows", "product_id_max", "city_nunique", "kind_nunique"]


def test_join_summary_gives_the_value_of_a_text_column_with_one_value_per_key(monkeypatch):
    # a table of one row per key that repeats a few of its rows: the summary keeps the values
    df = pd.DataFrame({"id": [1, 2, 3, 4]})
    other = pd.DataFrame(
        {
            "id": [1, 1, 2, 3, 3, 3],
            "brand": ["a", "a", "b", "c", "d", "d"],
            "model": ["m1", "m1", "m2", "m3", "m3", None],
            "day": pd.to_datetime(["2024-01-01"] * 6),
        }
    )
    params = {"other_dataset_id": 1, "key": "id", "summarize": True, "stats": "mean"}
    out, _ = run_op("join", df, params, other)
    # model has one value for every key that has one; brand two for one key of three
    assert [c for c in out.columns if c in ("brand", "model", "day")] == ["model"]
    assert list(out["model"].fillna("-")) == ["m1", "m2", "m3", "-"]
    assert "model_nunique" in out.columns
    # with a smaller share asked for, brand too: of a key with several values, the most frequent
    monkeypatch.setattr(frame_ops, "_ONE_VALUE", 0.6)
    out, _ = run_op("join", df, params, other)
    assert list(out["brand"].fillna("-")) == ["a", "b", "d", "-"]


def test_join_summarize_takes_the_statistics_named_including_the_last_value_and_the_spread():
    df = pd.DataFrame({"id": [1, 2, 3]})
    other = pd.DataFrame(
        {
            "id": [1, 1, 1, 2],
            "amount": [10.0, 30.0, np.nan, 5.0],
            "n": [1, 2, 3, 4],
            "kind": ["a", "b", "a", "a"],
        }
    )
    params = {"other_dataset_id": 1, "key": "id", "summarize": True, "stats": "last, std,last"}
    out, _ = run_op("join", df, params, other)
    assert list(out.columns) == [
        "id",
        "rows",
        "amount_last",
        "amount_std",
        "n_last",
        "n_std",
        "kind_nunique",
    ]
    # the last value that is not empty, in the order of the rows; a spread needs two values
    assert list(out["amount_last"].fillna(-1)) == [30.0, 5.0, -1]
    assert list(out["n_last"].fillna(-1)) == [3, 4, -1]
    assert out["amount_std"].iloc[0] == pytest.approx(np.std([10.0, 30.0], ddof=1))
    assert np.isnan(out["amount_std"].iloc[1])
    for text in ("median", "", "mean,,bogus"):
        with pytest.raises(ModuleError, match="stats must name"):
            run_op("join", df, {**params, "stats": text}, other)


def test_join_adds_only_the_chosen_columns_and_summarizes_only_those():
    df = pd.DataFrame({"id": [1, 2, 3]})
    other = pd.DataFrame(
        {"id": [1, 1, 2], "ref": [7, 8, 9], "amount": [10.0, 30.0, 5.0], "kind": ["a", "b", "a"]}
    )
    one_each = other.iloc[[0, 2]]
    args = {"other_dataset_id": 1, "key": "id"}
    out, _ = run_op("join", df, {**args, "columns": ["amount", "id"]}, one_each)
    assert list(out.columns) == ["id", "amount"]  # the key is not added twice
    out, _ = run_op("join", df, {**args, "summarize": True, "columns": ["amount"]}, other)
    assert list(out.columns) == [
        "id",
        "rows",
        *[f"amount_{h}" for h in ("mean", "min", "max", "sum")],
    ]
    with pytest.raises(ModuleError, match="unknown columns"):
        run_op("join", df, {**args, "columns": ["zz"]}, one_each)


def test_join_matches_a_number_with_the_same_text():
    df = pd.DataFrame({"id": [1, 2, 3]})
    other = pd.DataFrame({"id": ["2", "3", "x"], "v": [20, 30, 99]})
    out, _ = run_op("join", df, {"other_dataset_id": 1, "key": "id"}, other)
    assert list(out["id"]) == [1, 2, 3]  # the key keeps its type
    assert list(out["v"].fillna(-1)) == [-1, 20, 30]


def test_join_matches_a_whole_float_with_the_same_text():
    df = pd.DataFrame({"id": [1.0, 2.0, None]})
    other = pd.DataFrame({"id": ["1", "2"], "v": [10, 20]})
    out, _ = run_op("join", df, {"other_dataset_id": 1, "key": "id"}, other)
    assert list(out["v"].fillna(-1)) == [10, 20, -1]


def test_join_summarize_works_when_the_key_is_named_like_a_summary_column():
    df = pd.DataFrame({"rows": [1, 2], "x_mean": [5, 6]})
    other = pd.DataFrame({"rows": [1, 1, 2], "x_mean": [3, 4, 5], "k": ["a", "b", "a"]})
    out, _ = run_op("join", df, {"other_dataset_id": 1, "key": "rows", "summarize": True}, other)
    assert list(out["rows_2"]) == [2, 1]  # the number of rows, named apart from the key
    assert list(out["x_mean_mean"]) == [3.5, 5.0]
    out, _ = run_op(
        "join", df, {"other_dataset_id": 1, "key": "x_mean", "other_key": "k", "summarize": True},
        pd.DataFrame({"k": [5, 5, 6], "x_mean": [1, 3, 5]}),
    )  # fmt: skip
    assert list(out["x_mean_mean"].fillna(-1)) == [2.0, 5.0]


def test_join_refuses_repeated_keys_unknown_columns_and_a_missing_dataset():
    df = pd.DataFrame({"id": [1, 2]})
    with pytest.raises(ModuleError, match="summarize it"):
        run_op("join", df, {"other_dataset_id": 1, "key": "id"}, pd.DataFrame({"id": [1, 1]}))
    with pytest.raises(ModuleError, match="unknown column 'zz'"):
        run_op("join", df, {"other_dataset_id": 1, "key": "id", "other_key": "zz"}, df)
    with pytest.raises(ModuleError, match="second dataset"):
        run_op("join", df, {"other_dataset_id": 1, "key": "id"})


def test_join_over_the_cell_cap_names_the_counts_and_how_to_make_it_smaller(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 20)
    df = pd.DataFrame({"id": [1, 2, 3], "a": [1, 2, 3], "b": [1, 2, 3]})
    other = pd.DataFrame({"id": [1, 2, 3], **{c: [1, 2, 3] for c in "wxyz"}})
    args = {"other_dataset_id": 1, "key": "id"}
    with pytest.raises(ModuleError, match="21 cells") as error:
        run_op("join", df, args, other)
    text = str(error.value)
    assert "3 rows x 3 columns of this dataset + 4 new columns" in text
    assert "Slice columns" in text and "'columns'" in text
    out, _ = run_op("join", df, {**args, "columns": ["w", "x", "y"]}, other)  # 3 x 6 fits
    assert out.shape == (3, 6)


def test_join_by_several_key_columns_matches_the_whole_key():
    df = pd.DataFrame({"shop": [1, 1, 2, 2, None], "item": [5, 6, 5, 6, 5]})
    other = pd.DataFrame({"s": [1, 2, 2], "i": ["5", "5", "6"], "n": [10, 20, 30]})
    out, _ = run_op(
        "join",
        df,
        {"other_dataset_id": 1, "keys": ["shop", "item"], "other_keys": ["s", "i"]},
        other,
    )
    assert list(out.columns) == ["shop", "item", "n"]
    # item 5 of shop 1 and of shop 2 differ; a shop and item pair absent from the other
    # dataset, and a pair with a missing part, get nothing
    assert list(out["n"].fillna(-1)) == [10, -1, 20, 30, -1]


def test_join_by_several_key_columns_refuses_a_repeated_pair_and_summarizes_it():
    df = pd.DataFrame({"a": [1, 1, 2], "b": ["x", "y", "x"]})
    other = pd.DataFrame({"a": [1, 1, 2], "b": ["x", "x", "x"], "v": [1.0, 3.0, 5.0]})
    with pytest.raises(ModuleError, match="'a', 'b' repeat"):
        run_op("join", df, {"other_dataset_id": 1, "keys": ["a", "b"]}, other)
    out, _ = run_op(
        "join", df, {"other_dataset_id": 1, "keys": ["a", "b"], "summarize": True}, other
    )
    assert list(out.columns)[:2] == ["a", "b"] and "rows" in out.columns
    assert list(out["rows"].fillna(0)) == [2, 0, 1]
    assert list(out["v_mean"].fillna(-1)) == [2.0, -1, 5.0]
    # one name where the other has two does not repeat a pair that is different
    ok = other.assign(b=["x", "y", "x"])
    out, _ = run_op("join", df, {"other_dataset_id": 1, "keys": ["a", "b"]}, ok)
    assert list(out["v"]) == [1.0, 3.0, 5.0]


def test_join_by_several_key_columns_refuses_unclear_keys():
    df = pd.DataFrame({"a": [1], "b": [2]})
    for params, message in (
        ({"key": "a", "keys": ["a", "b"]}, "not both"),
        ({"keys": ["a", "a"]}, "names a column twice"),
        ({"keys": ["a", "b"], "other_key": "a"}, "same number"),
        ({}, "name the key"),
        ({"keys": ["a", "zz"]}, "unknown column 'zz'"),
    ):
        with pytest.raises(ModuleError, match=message):
            run_op("join", df, {"other_dataset_id": 1, **params}, df)


def test_a_japanese_column_passes_through_the_ops():
    df = pd.DataFrame({"年齢": [30, 20, 25], "名前": ["さ", "た", "な"]})
    out, _ = run_op("sort", df, {"column": "年齢"})
    assert list(out["名前"]) == ["た", "な", "さ"]
    out, _ = run_op("cslice", df, {"columns": ["名前"]})
    assert list(out.columns) == ["名前"]
    out, _ = run_op("replace", df, {"column": "名前", "row_conditions": "年齢 > 24", "value": "★"})
    assert list(out["名前"]) == ["★", "た", "★"]


@pytest.mark.parametrize(
    ("op", "params", "other", "message"),
    [
        ("cbind", {"other_dataset_id": 1}, expect(y=[1, 2]), "same number of rows"),
        ("rbind", {"other_dataset_id": 1}, expect(id=[1]), "same columns"),
        ("concat", {"other_dataset_id": 1}, expect(y=[1, 2]), "same number of rows"),
        ("cbind", {"other_dataset_id": 1}, None, "second dataset"),
        ("cslice", {"columns": ["nope"]}, None, "unknown columns: ['nope']"),
        ("floor", {"columns": ["名前"]}, None, "not numeric"),
        ("sort", {"column": "nope"}, None, "unknown column 'nope'"),
        ("pivot", {"index": "id", "column": "nope", "value": "x"}, None, "unknown column 'nope'"),
        ("replace", {"column": "id", "value": "abc"}, None, "'abc'"),
        ("rslice", {"row_conditions": "id ~ 3"}, None, "cannot read the condition"),
        ("rslice", {"row_conditions": "nope == 3"}, None, "unknown column 'nope'"),
        ("rslice", {"row_conditions": "nope is empty"}, None, "unknown column 'nope'"),
        ("rslice", {"row_conditions": "id > abc"}, None, "'abc'"),
        ("split", {"train_ratio": 0}, None, "train_ratio"),
        ("tokenize", {"target_column": "nope"}, None, "unknown column 'nope'"),
        ("tokenize", {"target_column": "id"}, None, "text column"),
        ("tokenize", {"target_column": "g", "mode": "delimiter"}, None, "needs a delimiter"),
    ],
)
def test_bad_op_inputs_are_module_errors(op, params, other, message):
    with pytest.raises(ModuleError, match=re.escape(message)):
        run_op(op, frame(), params, other=other)


# --- k-means and low-rank ------------------------------------------------------------------


def blobs(n=60, seed=0):
    rng = np.random.default_rng(seed)
    centers = np.array([[0.0, 0.0], [8.0, 8.0], [-8.0, 6.0]])
    points = np.vstack([c + rng.normal(scale=0.5, size=(n // 3, 2)) for c in centers])
    return pd.DataFrame({"a": points[:, 0], "b": points[:, 1], "label": ["x"] * n})


def test_kmeans_predict_reproduces_the_training_assignments():
    df = blobs()
    trained, state = run_op("kmeans_train", df, {"columns": ["a", "b"], "k": 3, "seed": 1})
    assert list(trained.columns) == ["cluster"]
    assert sorted(set(trained["cluster"])) == [0, 1, 2]
    # the three blobs are recovered: 20 points each, one label per blob
    assert sorted(np.bincount(trained["cluster"])) == [20, 20, 20]
    assert len(set(trained["cluster"][:20])) == 1
    # the state is plain JSON and is all that predict needs
    again = json.loads(json.dumps(state, allow_nan=False))
    predicted, none = run_op(
        "kmeans_predict", df, {"module_model_id": 1, "output_columns": ["label"]}, state=again
    )
    assert none is None
    assert list(predicted.columns) == ["cluster", "label"]
    assert list(predicted["cluster"]) == list(trained["cluster"])
    # a fresh point near a blob joins it
    near = pd.DataFrame({"a": [7.9], "b": [8.2], "label": ["n"]})
    got = run_op("kmeans_predict", near, {"module_model_id": 1}, state=again)[0]["cluster"][0]
    assert got == trained["cluster"][20]


def test_kmeans_state_is_stable_for_a_seed_and_standardizes():
    df = blobs().assign(c=lambda d: d["a"] * 1000)
    _, s1 = run_op("kmeans_train", df, {"columns": ["a", "b", "c"], "k": 3, "seed": 5})
    _, s2 = run_op("kmeans_train", df, {"columns": ["a", "b", "c"], "k": 3, "seed": 5})
    assert s1 == s2
    assert set(s1) == {"type", "columns", "means", "scales", "centers"}
    assert s1["type"] == "kmeans" and s1["columns"] == ["a", "b", "c"]
    assert s1["scales"][2] == pytest.approx(1000 * s1["scales"][0])
    raw = run_op("kmeans_train", df, {"columns": ["a", "b"], "k": 3, "standardize": False})[1]
    assert raw["scales"] == [1.0, 1.0]


def test_kmeans_fills_gaps_with_the_column_mean_and_handles_constant_columns():
    df = expect(a=[1.0, 2.0, np.nan, 10.0, 11.0, 12.0], k=[7.0] * 6)
    out, state = run_op("kmeans_train", df, {"columns": ["a", "k"], "k": 2, "seed": 0})
    assert state["means"][0] == pytest.approx(np.nanmean(df["a"]))
    assert state["scales"][1] == 1.0  # constant column: no division by zero
    assert out["cluster"][2] == out["cluster"][3]  # the mean (7.2) is nearer 11 than 1.5
    json.dumps(state, allow_nan=False)


@pytest.mark.parametrize("op", ["kmeans_train", "gmm_train", "lowrank_train", "isolation_train"])
def test_without_columns_an_id_and_a_column_of_one_value_are_left_out_and_named(op):
    df = blobs().drop(columns="label").assign(id=range(60), one=5.0, step=lambda d: d["id"] % 3)
    module = get_builtin(op)
    params = validate_args(module.params, {"k": 3} if op == "kmeans_train" else {})
    out = module.run(df, params, ModuleContext())
    assert out.state["columns"] == ["a", "b", "step"]  # a whole number that repeats stays
    note = out.notes[0]  # (the mixture tells its fit after it)
    assert note["kind"] == "columns_left_out" and note["columns"] == ["id", "one"]
    assert "id, one" in note["message"]
    named = validate_args(module.params, {**params, "columns": ["a", "b", "id"]})
    assert module.run(df, named, ModuleContext()).state["columns"] == ["a", "b", "id"]


def test_kmeans_needs_numbers_and_says_which_columns_are_not():
    df = blobs().assign(flag=True, when=pd.Timestamp("2024-01-01"))
    named = {"columns": ["a", "label", "flag", "when"], "k": 2}
    with pytest.raises(ModuleError, match=r"not numeric: \['label', 'flag', 'when'\]"):
        run_op("kmeans_train", df, named)
    out, _ = run_op("kmeans_train", df, {"columns": ["a", "b"], "k": 2})
    assert len(out) == len(df)


@pytest.mark.parametrize("op", ["kmeans_train", "gmm_train", "lowrank_train", "isolation_train"])
def test_without_columns_only_the_number_columns_are_used_beside_text_flags_and_dates(op):
    names = [f"n{i}" for i in range(60)]
    df = blobs().assign(flag=True, when=pd.Timestamp("2024-01-01"), name=names)
    params = {"k": 3} if op == "kmeans_train" else {}
    out, state = run_op(op, df, params)
    assert state["columns"] == ["a", "b"] and len(out) == len(df)
    with_id = df.assign(id=range(60))  # an id left out, and the text still not read
    assert run_op(op, with_id, params)[1]["columns"] == ["a", "b"]
    with pytest.raises(ModuleError, match="no number columns"):
        run_op(op, df[["label", "name"]], params)


def test_without_columns_the_note_names_the_columns_that_are_not_numbers():
    module = get_builtin("lowrank_train")
    params = validate_args(module.params, {})
    texts = {f"t{i}": ["7"] * 60 for i in range(12)}  # numbers written as text
    out = module.run(blobs().assign(**texts), params, ModuleContext())
    (note,) = out.notes
    assert note["kind"] == "columns_not_numbers" and note["more"] == 3
    assert note["columns"] == ["label", *[f"t{i}" for i in range(9)]]
    assert "label, t0," in note["message"] and "t8 and 3 more" in note["message"]
    assert "number(column)" in note["message"]
    assert module.run(blobs().drop(columns="label"), params, ModuleContext()).notes == ()


@pytest.mark.parametrize(
    ("df", "params", "message"),
    [
        (blobs(), {"k": 100, "columns": ["a"]}, "k=100"),
        (expect(a=[1.0, 1.0, 1.0]), {"k": 2}, "distinct"),
        (expect(a=[np.nan, np.nan]), {"k": 1}, "no values"),
        (expect(a=[1.0, np.inf]), {"k": 1}, "not finite"),
        (blobs(), {"k": 2, "columns": ["a", "zz"]}, "unknown columns: ['zz']"),
    ],
)
def test_kmeans_rejects_unusable_data(df, params, message):
    with pytest.raises(ModuleError, match=re.escape(message)):
        run_op("kmeans_train", df, params)


def test_kmeans_predict_checks_the_model_and_the_columns():
    _, state = run_op("kmeans_train", blobs(), {"columns": ["a", "b"], "k": 2})
    with pytest.raises(ModuleError, match="missing columns: \\['b'\\]"):
        run_op("kmeans_predict", blobs().drop(columns="b"), {"module_model_id": 1}, state=state)
    with pytest.raises(ModuleError, match="not a k-means model"):
        run_op("kmeans_predict", blobs(), {"module_model_id": 1}, state={"type": "lowrank"})
    with pytest.raises(ModuleError, match="not numeric"):
        run_op("kmeans_predict", blobs().assign(a="s"), {"module_model_id": 1}, state=state)


def stretched(n=90, seed=0):
    """Three groups, one of them long and thin: k-means splits it, a full mixture does not."""
    rng = np.random.default_rng(seed)
    a = rng.normal([0.0, 0.0], [6.0, 0.3], (n // 3, 2))
    b = rng.normal([0.0, 4.0], [0.5, 0.5], (n // 3, 2))
    c = rng.normal([7.0, 8.0], [0.5, 0.5], (n // 3, 2))
    points = np.vstack([a, b, c])
    return pd.DataFrame({"a": points[:, 0], "b": points[:, 1], "label": ["x"] * n})


def test_gmm_assign_reproduces_the_training_assignments_from_a_json_state():
    df = blobs()
    params = {"columns": ["a", "b"], "n_components": 3, "seed": 1, "probability": True}
    trained, state = run_op("gmm_train", df, params)
    assert list(trained.columns) == ["cluster", "cluster_probability"]
    assert sorted(np.bincount(trained["cluster"])) == [20, 20, 20]
    assert len(set(trained["cluster"][:20])) == 1
    assert trained["cluster_probability"].between(0, 1).all()
    again = json.loads(json.dumps(state, allow_nan=False))
    predicted, none = run_op(
        "gmm_predict", df, {"module_model_id": 1, "output_columns": ["label"]}, state=again
    )
    assert none is None and list(predicted.columns) == ["cluster", "label"]
    assert list(predicted["cluster"]) == list(trained["cluster"])


def test_gmm_assignments_are_sklearns_and_stable_for_a_seed():
    from sklearn.mixture import GaussianMixture

    df = stretched()
    params = {"columns": ["a", "b"], "n_components": 3, "seed": 3, "standardize": False}
    out, s1 = run_op("gmm_train", df, params)
    _, s2 = run_op("gmm_train", df, params)
    assert s1 == s2
    sk = GaussianMixture(3, covariance_type="full", random_state=3).fit(df[["a", "b"]])
    assert list(out["cluster"]) == list(sk.predict(df[["a", "b"]]))  # the state alone reproduces it
    long_group = out["cluster"][:30]
    assert long_group.nunique() == 1  # the long, thin group stays one cluster
    diag, state = run_op("gmm_train", df, {**params, "covariance": "diag", "bayesian": True})
    assert state["covariance"] == "diag" and len(diag) == len(df)


def test_gmm_power_transform_is_kept_in_the_state_and_applied_when_assigning():
    rng = np.random.default_rng(4)
    df = pd.DataFrame({"a": np.exp(rng.normal(size=200)), "b": rng.normal(size=200)})
    _, plain = run_op("gmm_train", df, {"n_components": 2, "seed": 0})
    out, state = run_op("gmm_train", df, {"n_components": 2, "seed": 0, "power_transform": True})
    assert plain["power_transform"] is False and plain["lambdas"] == [0.0, 0.0]
    assert state["power_transform"] is True and state["lambdas"][0] != 0.0
    again = run_op("gmm_predict", df, {"module_model_id": 1}, state=state)[0]
    assert list(again["cluster"]) == list(out["cluster"])


def test_gmm_tells_the_cluster_sizes_and_the_bic():
    module = get_builtin("gmm_train")
    params = validate_args(module.params, {"columns": ["a", "b"], "n_components": 3})
    notes = module.run(blobs(), params, ModuleContext()).notes
    assert notes[0]["kind"] == "mixture_fit" and sorted(notes[0]["sizes"]) == [20, 20, 20]
    assert "BIC" in notes[0]["message"] and np.isfinite(notes[0]["bic"])


@pytest.mark.parametrize(
    ("df", "params", "message"),
    [
        (blobs(), {"n_components": 100, "columns": ["a"]}, "n_components=100"),
        (
            blobs().assign(flag=True),
            {"n_components": 2, "columns": ["a", "label", "flag"]},
            "not numeric: ['label', 'flag']",
        ),
        (expect(a=[np.nan, np.nan]), {"n_components": 1}, "no values"),
        (
            pd.DataFrame(np.zeros((60, 200))).add_prefix("c"),
            {"n_components": 10},
            "use covariance 'diag'",
        ),
    ],
)
def test_gmm_rejects_unusable_data(df, params, message):
    with pytest.raises(ModuleError, match=re.escape(message)):
        run_op("gmm_train", df, params)


def test_gmm_assign_checks_the_model_and_the_columns():
    _, state = run_op("gmm_train", blobs(), {"columns": ["a", "b"], "n_components": 2})
    with pytest.raises(ModuleError, match="missing columns: \\['b'\\]"):
        run_op("gmm_predict", blobs().drop(columns="b"), {"module_model_id": 1}, state=state)
    with pytest.raises(ModuleError, match="not a Gaussian mixture model"):
        run_op("gmm_predict", blobs(), {"module_model_id": 1}, state={"type": "kmeans"})


def low_rank(n=40, seed=0):
    rng = np.random.default_rng(seed)
    w = rng.random((n, 2))
    h = rng.random((2, 6))
    return pd.DataFrame(w @ h, columns=list("abcdef"))


def test_an_isolation_forest_too_large_to_keep_is_refused():
    df = pd.DataFrame(np.random.default_rng(0).uniform(size=(20_000, 2)), columns=["a", "b"])
    with pytest.raises(ModuleError, match="lower n_estimators or sample_size"):
        run_op("isolation_train", df, {"n_estimators": 500, "sample_size": 10_000})


def test_isolation_forest_scores_are_those_of_the_library():
    rng = np.random.default_rng(0)
    df = pd.DataFrame(rng.normal(size=(600, 3)), columns=["a", "b", "c"])
    df.loc[0, ["a", "b"]] = [9.0, -9.0]
    df["name"] = "x"
    params = {"n_estimators": 30, "sample_size": 128, "seed": 7, "output_columns": ["a"]}
    out, state = run_op("isolation_train", df, params)
    assert list(out.columns) == ["anomaly_score", "a"]
    matrix = df[["a", "b", "c"]].to_numpy()
    library = IsolationForest(n_estimators=30, max_samples=128, random_state=7).fit(matrix)
    np.testing.assert_allclose(out["anomaly_score"], -library.score_samples(matrix), rtol=1e-9)
    assert out["anomaly_score"].idxmax() == 0 and out["anomaly_score"][0] > 0.7

    state = json.loads(json.dumps(state))
    other = pd.DataFrame({"a": [0.0, 20.0, None], "b": [0.0, 20.0, 0.0], "c": [0.0, 20.0, 0.0]})
    scores, _ = run_op("isolation_predict", other, {"module_model_id": 1}, state=state)
    assert scores["anomaly_score"][1] > scores["anomaly_score"][0]
    state["trees"][0]["left"][0] = 0  # a walk that would never end
    with pytest.raises(ModuleError, match="damaged"):
        run_op("isolation_predict", other, {"module_model_id": 1}, state=state)


def test_a_stored_forest_beyond_the_limits_of_a_fit_is_refused():
    df = pd.DataFrame({"a": [1.0, 2.0, 3.0]})
    _, state = run_op("isolation_train", df, {"n_estimators": 1})

    def refused(**changed):
        with pytest.raises(ModuleError, match="damaged"):
            run_op("isolation_predict", df, {"module_model_id": 1}, state=state | changed)

    def chain(n):
        down = [i + 1 for i in range(n - 1)] + [-1]
        tree = {"feature": [0] * n, "threshold": [9.0] * n, "size": [1] * n}
        return tree | {"left": down, "right": down}

    def path(n):  # a chain whose other children are leaves, each with one parent
        nodes = 2 * n + 1
        left, right = [-1] * nodes, [-1] * nodes
        for i in range(n):
            left[2 * i], right[2 * i] = 2 * i + 2, 2 * i + 1
        tree = {"feature": [0] * nodes, "threshold": [9.0] * nodes, "size": [1] * nodes}
        return tree | {"left": left, "right": right}

    refused(trees=[path(40)])  # deeper than any fit
    refused(trees=state["trees"] * 501)
    refused(trees=[chain(3) | {"left": [[-1]] * 3}])  # would broadcast
    refused(trees=[chain(3) | {"threshold": [10**400] * 3}])
    refused(sample_size=10**400)
    shared = chain(3)  # both children of a node are the same node
    refused(trees=[shared])
    refused(means=[[[0.0]]] * 3)
    refused(means=5.0)


@pytest.mark.parametrize("method", ["svd", "nmf"])
def test_lowrank_projection_is_rebuilt_from_the_json_state(method):
    df = low_rank()
    out, state = run_op("lowrank_train", df, {"method": method, "n_components": 2, "seed": 3})
    assert list(out.columns) == ["component_1", "component_2"]
    assert set(state) == {"type", "method", "columns", "means", "components"}
    rebuilt = json.loads(json.dumps(state, allow_nan=False))
    again, _ = run_op("lowrank_predict", df, {"module_model_id": 1}, state=rebuilt)
    assert list(again.columns) == ["component_1", "component_2"]
    np.testing.assert_allclose(again.to_numpy(), out.to_numpy(), rtol=0, atol=1e-9)
    # the rank-2 data is explained by two components
    recon = out.to_numpy() @ np.array(state["components"])
    assert np.linalg.norm(recon - df.to_numpy()) / np.linalg.norm(df.to_numpy()) < 0.05


@pytest.mark.parametrize("method", ["svd", "nmf"])
def test_lowrank_reconstruction_error_is_large_for_a_row_unlike_the_others(method):
    df = low_rank()  # rank 2: two components rebuild every row
    params = {"method": method, "n_components": 2, "seed": 3, "error": True}
    out, state = run_op("lowrank_train", df, params)
    assert list(out.columns) == ["component_1", "component_2", "reconstruction_error"]
    assert out["reconstruction_error"].max() < 1e-3 * (df.to_numpy() ** 2).sum(axis=1).min()
    odd = df.head(3).copy()
    odd.loc[1, "c"] += 5.0  # off the plane the model learned
    scored, _ = run_op("lowrank_predict", odd, {"module_model_id": 1, "error": True}, state=state)
    assert scored["reconstruction_error"].idxmax() == 1 and scored["reconstruction_error"][1] > 1
    plain, _ = run_op("lowrank_predict", odd, {"module_model_id": 1}, state=state)
    assert "reconstruction_error" not in plain.columns  # only when asked for


def test_lowrank_svd_error_is_the_squares_the_components_leave():
    rng = np.random.default_rng(1)
    df = pd.DataFrame(rng.normal(size=(50, 5)), columns=list("abcde"))
    out, _ = run_op("lowrank_train", df, {"n_components": 2, "error": True})
    left = (df.to_numpy() ** 2).sum(axis=1) - (out[["component_1", "component_2"]] ** 2).sum(axis=1)
    np.testing.assert_allclose(out["reconstruction_error"], left, rtol=1e-9, atol=1e-9)


def test_lowrank_keeps_requested_columns_and_fills_gaps():
    df = low_rank().assign(keep=range(40))
    df.loc[3, "b"] = np.nan
    out, state = run_op("lowrank_train", df, {"columns": list("abcdef"), "n_components": 3})
    assert state["means"][1] == pytest.approx(df["b"].mean())
    assert out.notna().all().all()
    predicted, _ = run_op(
        "lowrank_predict", df, {"module_model_id": 1, "output_columns": ["keep"]}, state=state
    )
    assert list(predicted.columns) == ["component_1", "component_2", "component_3", "keep"]


@pytest.mark.parametrize(
    ("df", "params", "message"),
    [
        (low_rank(), {"method": "nmf", "n_components": 2, "columns": ["a"]}, "at most 1"),
        (low_rank(), {"n_components": 7}, "at most 6"),
        (low_rank().assign(a=lambda d: d["a"] - 5), {"method": "nmf"}, "negative"),
        (low_rank().assign(s="x"), {"columns": ["a", "s"]}, "not numeric: ['s']"),
    ],
)
def test_lowrank_rejects_unusable_input(df, params, message):
    with pytest.raises(ModuleError, match=re.escape(message)):
        run_op("lowrank_train", df, params)


def test_module_state_is_json_only():
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        assert "pickle" not in text and "joblib" not in text, path


def test_nmf_projection_is_non_negative_and_deterministic():
    h = np.array([[1.0, 0.0, 2.0], [0.0, 1.0, 1.0]])
    x = np.array([[1.0, 2.0, 4.0], [0.0, 0.0, 0.0]])
    w = unsupervised.nmf_project(x, h)
    assert (w >= 0).all() and np.array_equal(w, unsupervised.nmf_project(x, h))
    np.testing.assert_allclose(w @ h, x, atol=1e-3)


# --- output checks -------------------------------------------------------------------------


def test_validate_output_accepts_and_sanitizes_names():
    df = pd.DataFrame([[1, 2, 3]], columns=[" a ", "", "b"])
    out = validate_output(df)
    assert list(out.columns) == ["a", "column_2", "b"]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ([1, 2], "must return a DataFrame"),
        (None, "must return a DataFrame"),
        (pd.DataFrame([[1, 2]], columns=["a", "a"]), "duplicate column names: ['a']"),
        (pd.DataFrame([[1, 2]], columns=["a", 1]), "column names must be text"),
        (pd.DataFrame(index=[0, 1]), "no columns"),
    ],
)
def test_validate_output_rejects(value, message):
    with pytest.raises(ModuleError, match=re.escape(message)):
        validate_output(value)


def test_validate_output_caps_the_size(monkeypatch):
    assert registry.MAX_OUTPUT_CELLS == 150_000_000
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 4)
    with pytest.raises(ModuleError, match="4 cells") as error:
        validate_output(pd.DataFrame({"a": [1, 2, 3], "b": [1, 2, 3]}))
    assert "Slice columns" in str(error.value) and "fewer rows" in str(error.value)


# --- the shared flat-schema validator --------------------------------------------------------

ARRAY = {"properties": {"cols": {"type": "array", "items": {"type": "string"}, "maxItems": 2}}}


def test_validate_args_takes_lists_of_strings():
    assert validate_args(ARRAY, {"cols": ["a,b", "c"]}) == {"cols": ["a,b", "c"]}
    for bad in ("a", [1], ["a", "b", "c"], [["a"]]):
        with pytest.raises(ValueError, match="'cols'"):
            validate_args(ARRAY, {"cols": bad})


@pytest.mark.parametrize(
    "schema",
    [
        None,
        {},
        {"properties": []},
        {"properties": {"a": {"type": "object"}}},
        {"properties": {"a": {"type": "string", "pattern": ".*"}}},
        {"properties": {"a": {"type": "integer", "default": "x"}}},
        {"properties": {"a": {"type": "integer"}}, "required": ["b"]},
        {"properties": {"a": {"type": "string", "enum": "ab"}}},
        {"properties": {"a": {"type": "integer", "minimum": "1"}}},
    ],
)
def test_check_schema_rejects_malformed_schemas(schema):
    with pytest.raises(ValueError):
        check_schema(schema)


def test_a_module_cannot_declare_an_array_of_objects_or_numbers():
    check_schema({"properties": {"a": {"type": "array", "items": {"type": "string"}}}})
    for items in (
        {"type": "object"},
        {"type": "integer"},
        {"type": "integer", "minimum": "x"},
        "s",
    ):
        with pytest.raises(ValueError, match="unsupported keyword"):
            check_schema({"properties": {"a": {"type": "array", "items": items}}})


def test_an_array_of_objects_takes_only_lists_of_objects():
    schema = {"properties": {"a": {"type": "array", "items": {"type": "object"}}}}
    assert validate_args(schema, {"a": [{}, {"x": 1}]}) == {"a": [{}, {"x": 1}]}
    for bad in ([{}, 5], [1], "x", {"x": 1}):
        with pytest.raises(ValueError, match="'a' must be of type array"):
            validate_args(schema, {"a": bad})
    strings = {"properties": {"a": {"type": "array"}}}
    with pytest.raises(ValueError, match="'a' must be of type array"):
        validate_args(strings, {"a": [{}]})


# --- uploading, listing, deleting -----------------------------------------------------------

GOOD = """
MODULE = {
    "name": "Add",
    "kind": "frame",
    "params": {"type": "object", "properties": {"by": {"type": "integer", "default": 1}}},
}

def run(df, params, ctx):
    return df.assign(plus=df["id"] + params["by"])
"""


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "fione.db")
    db.migrate(c)
    yield c
    c.close()


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(tmp_path / "storage")


@pytest.fixture
def admin(conn):
    return auth.create_user(conn, "root", "pw-admin-1", Role.ADMIN)


@pytest.fixture
def editor(conn):
    return auth.create_user(conn, "ed", "pw-editor-1", Role.EDITOR)


@pytest.fixture
def viewer(conn):
    return auth.create_user(conn, "vi", "pw-viewer-1", Role.VIEWER)


def nothing_stored(conn, storage):
    return (
        storage.list("") == [] and conn.execute("SELECT COUNT(*) FROM modules").fetchone()[0] == 0
    )


def upload(conn, storage, admin, source=GOOD, module_id="add_one", **kw):
    return service.upload_module(conn, storage, admin, module_id, source.encode(), **kw)


def test_an_admin_uploads_a_module_and_its_metadata_is_stored(conn, storage, admin):
    info = upload(conn, storage, admin)
    assert (info.id, info.name, info.kind, info.builtin) == ("add_one", "Add", "frame", False)
    assert info.params["properties"]["by"]["default"] == 1
    assert storage.get("modules/add_one/module.py") == GOOD.encode()
    row = conn.execute("SELECT * FROM modules").fetchone()
    assert row["source_sha256"] == __import__("hashlib").sha256(GOOD.encode()).hexdigest()
    assert row["uploaded_by"] == admin.id and row["created_at"] > 0
    listed = service.list_modules(conn)
    assert [m.id for m in listed[:-1]] == [m.id for m in registry.builtin_modules()]
    assert listed[-1] == info and all(m.builtin for m in listed[:-1])


def test_uploaded_code_is_inspected_in_another_process_and_never_imported_here(
    conn, storage, admin, tmp_path, monkeypatch
):
    canary = tmp_path / "canary"
    source = GOOD + f"\nimport os\nopen({str(canary)!r}, 'a').write(str(os.getpid()) + '\\n')\n"

    def refuse(*args, **kwargs):
        raise AssertionError("uploaded code must not be loaded in this process")

    monkeypatch.setattr(importlib.util, "spec_from_file_location", refuse)
    monkeypatch.setattr(importlib.util, "module_from_spec", refuse)
    before = set(sys.modules)
    upload(conn, storage, admin, source)
    assert canary.read_text().split() != [] and str(os.getpid()) not in canary.read_text().split()
    assert set(sys.modules) - before == set()
    assert not any("add_one" in name or "canary" in name for name in sys.modules)


def test_the_inspect_process_gets_a_scrubbed_environment(
    conn, storage, admin, tmp_path, monkeypatch
):
    monkeypatch.setenv("FIONE_S3_SECRET_KEY", "hunter2")
    monkeypatch.setenv("SOME_TOKEN", "t")
    out = tmp_path / "env.json"
    source = (
        GOOD + f"\nimport os, json\nopen({str(out)!r}, 'w').write(json.dumps(dict(os.environ)))\n"
    )
    upload(conn, storage, admin, source)
    env = json.loads(out.read_text())
    assert not [k for k in env if k.startswith("FIONE")] and "SOME_TOKEN" not in env
    assert set(env) <= {"PATH", "HOME", "LANG", "__PYVENV_LAUNCHER__", "__CF_USER_TEXT_ENCODING"}
    assert env["HOME"] != os.environ["HOME"] and "hunter2" not in out.read_text()


def test_the_inspect_script_runs_where_fione_cannot_be_imported(tmp_path):
    # The image runs Fione from its source tree through PYTHONPATH, which -I ignores; -S also
    # drops the site-packages that make fione importable here. The module may still import fione,
    # as a job does, and its own `import inspect` must reach the standard library, not the script.
    module = tmp_path / "add.py"
    source = "import fione\n" + GOOD + "\nimport inspect\nassert inspect.isfunction(run)\n"
    module.write_text(source)
    command = service._inspect_command(module)
    assert command[:2] == [sys.executable, "-I"]
    proc = subprocess.run(
        [*command[:2], "-S", *command[2:]],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["has_run"] is True and out["module"]["name"] == "Add"


def test_only_an_admin_can_upload_and_nothing_is_read_first(
    conn, storage, editor, viewer, monkeypatch
):
    def boom(*args, **kwargs):
        raise AssertionError("must not look at the upload")

    monkeypatch.setattr(service, "_inspect", boom)
    for user in (editor, viewer):
        with pytest.raises(PermissionError):
            service.upload_module(conn, storage, user, "../evil", b"\xff not even text")
    assert nothing_stored(conn, storage)


@pytest.mark.parametrize(
    "module_id",
    [
        "../x",
        "a/b",
        "a\\b",
        "a\x00b",
        "Upper",
        "日本語",
        "",
        "1abc",
        "a" * 41,
        "a b",
        "a.b",
        ".hidden",
        "x\n",
        None,
        5,
    ],
)
def test_hostile_module_ids_are_refused(conn, storage, admin, module_id):
    with pytest.raises(ValueError):
        service.upload_module(conn, storage, admin, module_id, GOOD.encode())
    assert nothing_stored(conn, storage)
    with pytest.raises(ValueError):
        service.delete_module(conn, storage, admin, module_id)


def test_a_built_in_id_or_an_existing_module_cannot_be_taken(conn, storage, admin):
    with pytest.raises(ValueError, match="built-in"):
        upload(conn, storage, admin, module_id="cbind")
    upload(conn, storage, admin)
    with pytest.raises(ValueError, match="already"):
        upload(conn, storage, admin, GOOD.replace("Add", "Other"))
    assert storage.get("modules/add_one/module.py") == GOOD.encode()


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (b"x = 1\n" + b"#" * (256 * 1024), "256 KB"),
        (b"\xff\xfe nope", "UTF-8"),
        (b"def run(:\n", "syntax error"),
        (
            b"MODULE = {'name': 'x', 'kind': 'frame', 'params': {'properties': {}}}\n"
            b"raise SystemExit(0)\n",
            "did not",
        ),
        (b"x = 1\n", "MODULE"),
    ],
)
def test_bad_sources_are_module_errors_and_nothing_is_stored(conn, storage, admin, source, message):
    with pytest.raises(ModuleError, match=message):
        service.upload_module(conn, storage, admin, "bad", source)
    assert nothing_stored(conn, storage)


def test_a_syntax_error_is_found_without_running_anything(conn, storage, admin, monkeypatch):
    monkeypatch.setattr(service, "_inspect", lambda *a, **k: pytest.fail("ran the source"))
    with pytest.raises(ModuleError, match="line 1"):
        service.upload_module(conn, storage, admin, "bad", b"def run(:\n")


JUNK = "import os\nos.write(1, b'not json at all')\n" + GOOD
SLEEPER = "import time\ntime.sleep(60)\n" + GOOD
RAISER = "raise RuntimeError('boom at /secret/place/x.py')\n" + GOOD
EXITER = "import sys\nsys.exit(3)\n" + GOOD
HUGE = "import os\nos.write(1, b'x' * (2 << 20))\n" + GOOD
DEEP = "import os\nos.write(1, b'[' * 30000 + b']' * 30000)\n" + GOOD
FLOOD = "import os\nos.write(1, b'x' * (200 << 10))\n" + GOOD


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (JUNK, "metadata"),
        (SLEEPER, "longer than 1 s"),
        (RAISER, "RuntimeError"),
        (EXITER, "exit code 3"),
        (FLOOD, "metadata"),
        (HUGE, "File too large"),
        (DEEP, "metadata"),
    ],
)
def test_a_module_that_misbehaves_at_inspection_is_refused(conn, storage, admin, source, message):
    started = time.monotonic()
    with pytest.raises(ModuleError, match=message) as err:
        upload(conn, storage, admin, source, inspect_timeout=1.0)
    assert time.monotonic() - started < 8
    assert "/secret/place" not in str(err.value) and str(storage.root) not in str(err.value)
    assert nothing_stored(conn, storage)


@pytest.mark.parametrize(
    "module",
    [
        "{'name': 5, 'kind': 'frame', 'params': {'properties': {}}}",
        "{'name': 'x', 'kind': 'weird', 'params': {'properties': {}}}",
        "{'name': 'x', 'kind': 'frame', 'params': {'properties': {'a': {'type': 'object'}}}}",
        "{'name': 'x', 'kind': 'frame'}",
        "{'name': 'x', 'kind': 'predict', 'params': {'properties': {}}}",
        "{'name': '', 'kind': 'frame', 'params': {'properties': {}}}",
        "['not', 'a', 'dict']",
    ],
)
def test_malformed_metadata_is_refused(conn, storage, admin, module):
    with pytest.raises(ModuleError):
        upload(conn, storage, admin, f"MODULE = {module}\ndef run(df, params, ctx): return df\n")
    assert nothing_stored(conn, storage)


def test_a_module_without_run_is_refused(conn, storage, admin):
    source = "MODULE = {'name': 'x', 'kind': 'frame', 'params': {'properties': {}}}\n"
    with pytest.raises(ModuleError, match="run"):
        upload(conn, storage, admin, source)


def test_a_failed_store_leaves_no_row(conn, storage, admin, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "put", fail)
    with pytest.raises(OSError):
        upload(conn, storage, admin)
    assert nothing_stored(conn, storage)


def test_delete_module(conn, storage, admin, editor):
    upload(conn, storage, admin)
    with pytest.raises(PermissionError):
        service.delete_module(conn, storage, editor, "add_one")
    with pytest.raises(ValueError, match="built-in"):
        service.delete_module(conn, storage, admin, "kmeans_train")
    with pytest.raises(service.ModuleNotFound):
        service.delete_module(conn, storage, admin, "nothing_here")
    service.delete_module(conn, storage, admin, "add_one")
    assert nothing_stored(conn, storage) and not [
        m for m in service.list_modules(conn) if not m.builtin
    ]


def test_deleting_a_module_removes_the_states_it_trained(conn, storage, admin, project):
    upload(conn, storage, admin)

    def state(module_id):
        key = f"projects/{project.id}/module_models/{module_id}/state.json"
        storage.put(key, b"{}")
        conn.execute(
            "INSERT INTO module_models (project_id, module_id, name, state_key, created_at)"
            " VALUES (?, ?, ?, ?, 0)",
            (project.id, module_id, module_id, key),
        )
        return key

    mine, other = state("add_one"), state("kmeans_train")
    service.delete_module(conn, storage, admin, "add_one")
    rows = conn.execute("SELECT module_id FROM module_models").fetchall()
    assert [r[0] for r in rows] == ["kmeans_train"]
    assert not storage.exists(mine) and storage.exists(other)


# --- submitting -----------------------------------------------------------------------------


@pytest.fixture
def project(conn, editor):
    return projects.create_project(conn, editor, "demo")


def add_dataset(conn, storage, project, df=None, name="data", type=DatasetType.TRAIN):
    df = frame() if df is None else df
    return ingest.ingest_batches(storage, conn, project.id, name, type, [df])


def add_module_model(conn, project, module_id="kmeans_train", dataset_id=None):
    cur = conn.execute(
        "INSERT INTO module_models (project_id, module_id, name, state_key, source_dataset_id,"
        " created_at) VALUES (?, ?, 'm', 'k', ?, 1.0)",
        (project.id, module_id, dataset_id),
    )
    return cur.lastrowid


def test_submit_queues_a_validated_module_job(conn, storage, editor, project):
    data = add_dataset(conn, storage, project)
    job = service.submit_module(conn, editor, project.id, "sort", data.id, {"column": "x"})
    assert (job.kind, job.project_id, job.owner_id) == ("module", project.id, editor.id)
    assert job.payload == {
        "module_id": "sort",
        "dataset_id": data.id,
        "params": {"column": "x", "ascending": True},
        "name": None,
    }
    named = service.submit_module(
        conn, editor, project.id, "sort", data.id, {"column": "x"}, name="s"
    )
    assert named.payload["name"] == "s"
    assert store.get_job(conn, job.id).status.value == "queued"


def test_submit_permission_matrix(conn, storage, admin, editor, viewer, project):
    data = add_dataset(conn, storage, project)
    other_editor = auth.create_user(conn, "ed2", "pw-editor-2", Role.EDITOR)
    args = (project.id, "sort", data.id, {"column": "x"})
    service.submit_module(conn, admin, *args)
    with pytest.raises(PermissionError):
        service.submit_module(conn, viewer, *args)
    with pytest.raises(PermissionError):
        service.submit_module(conn, other_editor, *args)
    projects.share_project(conn, editor, project.id, "ed2", ProjectAccess.VIEWER)
    with pytest.raises(PermissionError):
        service.submit_module(conn, other_editor, *args)
    projects.share_project(conn, editor, project.id, "ed2", ProjectAccess.EDITOR)
    service.submit_module(conn, other_editor, *args)
    projects.share_project(conn, editor, project.id, "vi", ProjectAccess.EDITOR)
    with pytest.raises(PermissionError):  # a global viewer stays read-only
        service.submit_module(conn, viewer, *args)
    with pytest.raises(ProjectNotFound):
        service.submit_module(conn, editor, "missing", "sort", data.id, {"column": "x"})


@pytest.mark.parametrize(
    ("module_id", "params", "message"),
    [
        ("nope", {}, "unknown module"),
        ("../sort", {}, "unknown module"),
        ("sort", {}, "missing argument 'column'"),
        ("sort", {"column": 5}, "'column' must be of type string"),
        ("sort", {"column": "x", "extra": 1}, "unknown argument 'extra'"),
        ("sort", "x", "arguments must be an object"),
        ("cslice", {"columns": "id"}, "'columns' must be of type array"),
        ("split", {"seed": "1"}, "'seed' must be of type integer"),
        ("cbind", {"other_dataset_id": "1"}, "'other_dataset_id' must be of type integer"),
        ("cbind", {"other_dataset_id": True}, "'other_dataset_id' must be of type integer"),
    ],
)
def test_submit_rejects_bad_requests(conn, storage, editor, project, module_id, params, message):
    data = add_dataset(conn, storage, project)
    with pytest.raises(ValueError, match=re.escape(message)):
        service.submit_module(conn, editor, project.id, module_id, data.id, params)


@pytest.mark.parametrize("bad", [True, "1", 1.0, None])
def test_submit_requires_an_integer_dataset_id(conn, storage, editor, project, bad):
    add_dataset(conn, storage, project)
    with pytest.raises(ValueError, match="dataset_id"):
        service.submit_module(conn, editor, project.id, "sort", bad, {"column": "x"})
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_submit_checks_that_the_datasets_belong_to_the_project(conn, storage, editor, project):
    other_project = projects.create_project(conn, editor, "other")
    mine = add_dataset(conn, storage, project)
    theirs = add_dataset(conn, storage, other_project)
    with pytest.raises(DatasetNotFound):
        service.submit_module(conn, editor, project.id, "sort", theirs.id, {"column": "x"})
    with pytest.raises(DatasetNotFound):
        service.submit_module(conn, editor, project.id, "sort", 999, {"column": "x"})
    with pytest.raises(DatasetNotFound):
        service.submit_module(
            conn, editor, project.id, "cbind", mine.id, {"other_dataset_id": theirs.id}
        )
    ok = service.submit_module(
        conn, editor, project.id, "cbind", mine.id, {"other_dataset_id": mine.id}
    )
    assert ok.payload["params"] == {"other_dataset_id": mine.id}


def test_submit_checks_the_module_model(conn, storage, editor, project):
    other_project = projects.create_project(conn, editor, "other")
    mine = add_module_model(conn, project)
    theirs = add_module_model(conn, other_project)
    wrong_kind = add_module_model(conn, project, "lowrank_train")
    data = add_dataset(conn, storage, project)
    submit = lambda model_id: service.submit_module(  # noqa: E731
        conn, editor, project.id, "kmeans_predict", data.id, {"module_model_id": model_id}
    )
    assert submit(mine).payload["params"]["module_model_id"] == mine
    with pytest.raises(ValueError, match="unknown module model"):
        submit(theirs)
    with pytest.raises(ValueError, match="unknown module model"):
        submit(12345)
    with pytest.raises(ValueError, match="made by kmeans_train"):
        submit(wrong_kind)


def test_submit_accepts_uploaded_modules_and_their_declared_params(
    conn, storage, admin, editor, project
):
    upload(conn, storage, admin)
    data = add_dataset(conn, storage, project)
    job = service.submit_module(conn, editor, project.id, "add_one", data.id, {"by": 3})
    assert job.payload["params"] == {"by": 3}
    with pytest.raises(ValueError, match="'by' must be of type integer"):
        service.submit_module(conn, editor, project.id, "add_one", data.id, {"by": "x"})


def test_deleting_the_project_removes_its_module_models(conn, storage, editor, project):
    add_module_model(conn, project)
    projects.delete_project(conn, storage, editor, project.id)
    assert conn.execute("SELECT COUNT(*) FROM module_models").fetchone()[0] == 0


def test_deleting_the_dataset_keeps_the_model(conn, storage, editor, project):
    data = add_dataset(conn, storage, project)
    model_id = add_module_model(conn, project, dataset_id=data.id)
    projects.delete_dataset(conn, storage, data.id)
    row = conn.execute("SELECT * FROM module_models WHERE id = ?", (model_id,)).fetchone()
    assert row["source_dataset_id"] is None


# --- tokenize without user regexes -------------------------------------------------------------


def tokens(text, **params):
    out, _ = run_op("tokenize", expect(t=[text]), {"target_column": "t", **params})
    return [None if pd.isna(x) else x for x in out["t"]]


def test_tokenize_modes():
    assert tokens("a  b\tc,d", mode="whitespace") == ["a", "b", "c,d", None]
    assert tokens("a  b\tc,d") == ["a", "b", "c", "d", None]  # auto: word without kana
    assert tokens("a,b,,c", mode="delimiter", delimiter=",") == ["a", "b", "c", None]
    # the delimiter is literal text, not a pattern
    assert tokens("a.b.c", mode="delimiter", delimiter=".") == ["a", "b", "c", None]
    assert tokens("a(a+)+b", mode="delimiter", delimiter="(a+)+") == ["a", "b", None]
    # word: a run of letters is one token (no morphological analysis); auto splits Japanese
    text = "猫は可愛い。犬も、好き"
    assert tokens(text, mode="word") == ["猫は可愛い", "犬も", "好き", None]
    assert tokens(text) == tokens(text, mode="japanese")
    assert tokens("", mode="whitespace") == [None]


def test_tokenize_takes_no_regex():
    with pytest.raises(ValueError, match="unknown argument 'regex'"):
        run_op("tokenize", expect(t=["x"]), {"target_column": "t", "regex": "(a+)+$"})
    with pytest.raises(ModuleError, match="needs a delimiter"):
        tokens("x", mode="delimiter", delimiter="")
    with pytest.raises(ValueError, match="at most 20"):
        tokens("x", mode="delimiter", delimiter="x" * 21)


@pytest.mark.parametrize(
    "params",
    [{"mode": "whitespace"}, {"mode": "word"}, {"mode": "delimiter", "delimiter": "a"}],
)
def test_tokenize_is_linear_on_hostile_text(params):
    text = "a" * 24 + "!" + " ab" * 33_000
    started = time.monotonic()
    out = tokens(text, **params)
    assert time.monotonic() - started < 10 and len(out) > 1


# --- calc: a column computed from other columns ---------------------------------------------


def calc_frame():
    return pd.DataFrame(
        {
            "a": [1.0, 2.0, np.nan, 4.0, -3.0],
            "b": [2.0, 0.0, 5.0, np.nan, 3.0],
            "n": pd.array([1, 2, 3, None, 5], dtype="Int64"),
            "flag_x_1": [1, 0, 1, 1, 0],
            "flag_y_2": [0, 0, 1, np.nan, 1],
            "flag_t": ["u", "v", "u", "v", "u"],
            "unit price": [10.0, 20.0, 40.0, 5.0, 1.0],
            "名前": [1.0, 2.0, 3.0, 4.0, 5.0],
        }
    )


def calc(expression, df=None, name="out"):
    out, _ = run_op(
        "calc", calc_frame() if df is None else df, {"name": name, "expression": expression}
    )
    return out[name].to_numpy()


def test_calc_adds_one_float_column_and_leaves_the_rest_as_it_is():
    df = calc_frame().set_axis([10, 11, 12, 13, 14])
    out, _ = run_op("calc", df, {"name": " total ", "expression": "a + 1"})
    assert list(out.columns) == [*df.columns, "total"]
    assert out["total"].dtype == np.float64
    pd.testing.assert_frame_equal(out[list(df.columns)], df)
    assert out.index.tolist() == [10, 11, 12, 13, 14]


def test_calc_arithmetic_matches_pandas_with_empty_values():
    df = calc_frame()
    a, b = df["a"], df["b"]
    np.testing.assert_allclose(calc("a + b * 2 - 1"), a + b * 2 - 1, equal_nan=True)
    np.testing.assert_allclose(calc("-a ** 2 + +b"), -(a**2) + b, equal_nan=True)
    ratio = ((a - b) / (a + b)).replace([np.inf, -np.inf], np.nan)  # a + b is 0 in row 4
    np.testing.assert_allclose(calc("(a - b) / (a + b)"), ratio, equal_nan=True)
    np.testing.assert_allclose(calc("n * 2 + 0.5"), df["n"].astype(float) * 2 + 0.5, equal_nan=True)
    np.testing.assert_allclose(calc("a ** 0.5"), np.where(a >= 0, a**0.5, np.nan), equal_nan=True)


def test_calc_division_by_zero_and_other_infinite_results_are_empty():
    out = calc("a / b")  # b is 0 in row 1
    assert np.isnan(out[1]) and out[0] == 0.5 and out[4] == -1.0
    assert np.isnan(calc("1 / 0")).all() and np.isnan(calc("0 / 0")).all()
    assert np.isnan(calc("log(b)")[1]) and np.isnan(calc("exp(1000)")).all()
    inf = pd.DataFrame({"a": [np.inf, -np.inf, 1.0]})
    np.testing.assert_array_equal(calc("a", inf), [np.nan, np.nan, 1.0])


def test_calc_functions_match_numpy_and_pandas():
    df = calc_frame()
    a, b = df["a"], df["b"]
    np.testing.assert_allclose(calc("abs(a)"), a.abs(), equal_nan=True)
    np.testing.assert_allclose(calc("sqrt(abs(a))"), np.sqrt(a.abs()), equal_nan=True)
    np.testing.assert_allclose(calc("log1p(abs(a))"), np.log1p(a.abs()), equal_nan=True)
    np.testing.assert_allclose(calc("exp(a / 4)"), np.exp(a / 4), equal_nan=True)
    assert np.isnan(calc("sqrt(a)")[4]) and np.isnan(calc("log(a)")[4])
    np.testing.assert_allclose(calc("min2(a, b)"), np.minimum(a, b), equal_nan=True)
    np.testing.assert_allclose(calc("max2(a, 1)"), np.maximum(a, 1), equal_nan=True)
    np.testing.assert_allclose(calc("clip(a, -1, 2)"), a.clip(-1, 2), equal_nan=True)
    np.testing.assert_allclose(calc("floor(a)"), np.floor(a), equal_nan=True)
    np.testing.assert_allclose(calc("mod2(a, 3)"), np.mod(a, 3), equal_nan=True)
    assert np.isnan(calc("mod2(a, 0)")).all()
    np.testing.assert_allclose(calc("sin(radians(a))"), np.sin(np.radians(a)), equal_nan=True)
    np.testing.assert_allclose(calc("cos(radians(a))"), np.cos(np.radians(a)), equal_nan=True)
    np.testing.assert_allclose(calc("atan2(a, b)"), np.arctan2(a, b), equal_nan=True)
    np.testing.assert_array_equal(calc("isnull(a) + isnull(b)"), a.isna() * 1.0 + b.isna())
    np.testing.assert_array_equal(calc("where(a > 1, a, -1)"), np.where(a > 1, a, -1))
    np.testing.assert_array_equal(calc("where(a > 1, a, nan)"), np.where(a > 1, a, np.nan))


def test_calc_comparisons_and_booleans_give_zero_or_one():
    np.testing.assert_array_equal(calc("a > b"), [0, 1, 0, 0, 0])
    np.testing.assert_array_equal(calc("a == 4"), [0, 0, 0, 1, 0])
    np.testing.assert_array_equal(calc("a != 4"), [1, 1, 1, 0, 1])  # empty is not 4
    np.testing.assert_array_equal(calc("(a > 0) & (b > 0)"), [1, 0, 0, 0, 0])
    np.testing.assert_array_equal(calc("(a > 3) | (b > 4)"), [0, 0, 1, 1, 0])
    np.testing.assert_array_equal(calc("~(a > 0)"), [0, 0, 1, 0, 1])
    with pytest.raises(ModuleError, match="two values at a time"):
        calc("a > 0 & b > 0")  # reads as the chain a > (0 & b) > 0
    with pytest.raises(ModuleError, match="two values at a time"):
        calc("0 < a < 5")
    with pytest.raises(ModuleError, match="and/or"):
        calc("(a > 0) and (b > 0)")


def test_calc_rownumber_is_the_position_of_the_row_as_a_whole_number():
    df = calc_frame().iloc[::-1]  # the position, whatever the index
    positions = calc("rownumber()", df)
    assert positions.tolist() == list(range(1, len(df) + 1)) and positions.dtype == "int64"
    assert calc("rownumber() / 2", df).tolist()[:3] == [0.5, 1.0, 1.5]
    with pytest.raises(ModuleError, match="takes no argument"):
        calc("rownumber(a)", df)


def test_calc_row_functions_over_columns_and_patterns_skip_empty_values():
    df = calc_frame()
    flags = df[["flag_x_1", "flag_y_2"]]
    np.testing.assert_array_equal(calc('rowsum("flag_*_*")'), flags.sum(axis=1))
    np.testing.assert_array_equal(calc('rowcount("flag_*_*")'), flags.count(axis=1))
    np.testing.assert_allclose(calc('rowmean("flag_*_*")'), flags.mean(axis=1))
    np.testing.assert_allclose(calc("rowsum(a, b, 1)"), df[["a", "b"]].sum(axis=1) + 1)
    np.testing.assert_allclose(calc('rowsum("flag_x*", a)'), df[["flag_x_1", "a"]].sum(axis=1))
    np.testing.assert_allclose(calc('rowmax("flag_*_*")'), flags.max(axis=1))
    np.testing.assert_allclose(calc("rowmin(a, b, 2)"), np.fmin(df[["a", "b"]].min(axis=1), 2))
    both = pd.DataFrame({"a": [np.nan, 1.0], "b": [np.nan, 3.0]})
    out = calc("rowmean(a, b)", both)
    assert np.isnan(out[0]) and out[1] == 2.0
    assert np.isnan(calc("rowmax(a, b)", both)[0]) and calc("rowmax(a, b)", both)[1] == 3.0
    assert calc("rowmin(a, b)", both)[1] == 1.0
    assert calc("rowmax(a / 0, b)", both).tolist()[1] == 3.0  # an infinite value is empty
    probs = pd.DataFrame({"p_x": [0.7, 0.4], "p_y": [0.2, 0.35], "p_z": [0.1, 0.25]})
    assert calc('rowmax("p_*") < 0.5', probs).tolist() == [0, 1]  # a row no class is sure of
    assert calc("rowsum(a, b)", both).tolist() == [0.0, 4.0]
    with pytest.raises(ModuleError, match="no column matches 'zzz\\*'"):
        calc('rowsum("zzz*")')
    with pytest.raises(ModuleError, match="column 'flag_t' is not numeric"):
        calc('rowsum("flag_*")')
    with pytest.raises(ModuleError, match="at least one"):
        calc("rowsum()")


def test_calc_list_functions_take_statistics_of_the_numbers_in_json_lists():
    df = pd.DataFrame(
        {"b": ["[1.5,-2.0,3.25]", "[[1,2],[3,null]]", None, "no list", "[]"], "x": [1, 2, 3, 4, 5]}
    )

    def got(expression):
        return list(np.round(calc(expression, df), 4))

    assert got("listmean(b)")[:2] == [0.9167, 2.0] and np.isnan(got("listmean(b)")[2:]).all()
    assert got("listmin(b)")[:2] == [-2.0, 1.0] and got("listmax(b)")[:2] == [3.25, 3.0]
    assert got("liststd(b)")[:2] == [2.1826, 0.8165]  # of the numbers themselves
    assert got("listquantile(b, 0.5)")[:2] == [1.5, 2.0]
    assert got('listmax(col("b")) - listmin(b)')[:2] == [5.25, 2.0]
    assert np.isnan(got("listmax(b)")[2:]).all()  # missing, no list, an empty list
    with pytest.raises(ModuleError, match="a number from 0 to 1"):
        calc("listquantile(b, 2)", df)
    with pytest.raises(ModuleError, match="not lists"):
        calc("listmean(x)", df)


def test_calc_names_with_spaces_or_symbols_are_written_with_col():
    np.testing.assert_array_equal(calc('col("unit price") / 10'), [1, 2, 4, 0.5, 0.1])
    np.testing.assert_array_equal(calc('col("名前") * 2'), [2, 4, 6, 8, 10])
    np.testing.assert_array_equal(calc("名前 * 2"), [2, 4, 6, 8, 10])
    full = pd.DataFrame({"売上１": [1.0, 2.0], "ｶﾃｺﾞﾘ": [3.0, 4.0]})  # read as 売上1, カテゴリ
    np.testing.assert_array_equal(calc("売上１ + ｶﾃｺﾞﾘ", full), [4, 6])
    np.testing.assert_array_equal(calc('col("売上１") * 2', full), [2, 4])
    odd = pd.DataFrame({"a-b": [1.0, 2.0], "if": [3.0, 4.0], "nan": [5.0, 6.0]})
    np.testing.assert_array_equal(calc('col("a-b") + col("if") + nan', odd), [9, 12])
    with pytest.raises(ModuleError, match=r"unknown column 'unit prize'"):
        calc('col("unit price") + col("unit prize")')
    with pytest.raises(ModuleError, match=r'unknown column \'zz\'; write.*col\("zz"\)'):
        calc("zz + 1")
    with pytest.raises(ModuleError, match="takes one name in quotes"):
        calc("col(a)")


def test_calc_star_is_the_only_wildcard_and_works_in_the_middle():
    odd = pd.DataFrame(
        {"q?": [1.0], "qa": [2.0], "[ab]": [4.0], "a": [8.0], "b": [16.0], "a_x_b": [32.0]}
    )
    assert calc('rowsum("q?")', odd).tolist() == [1.0]  # ? is a question mark
    assert calc('rowsum("[ab]")', odd).tolist() == [4.0]  # not a set of a and b
    assert calc('rowsum("a*b")', odd).tolist() == [32.0]
    assert calc('rowsum("a*x*b", "q*")', odd).tolist() == [35.0]
    assert calc('rowcount("*")', odd).tolist() == [6.0]
    assert calc('rowcount("a_x_b", "a_x_b*", "*a_x_b", "a_x_b")', odd).tolist() == [1.0]  # once
    for pattern in ["a*a", "q?*?", "ab*", "*xa_x_b"]:
        with pytest.raises(ModuleError, match="no column matches"):
            calc(f'rowsum("{pattern}")', odd)


def test_calc_names_the_column_that_is_not_numeric():
    with pytest.raises(ModuleError, match="column 'flag_t' is not numeric"):
        calc("flag_t + 1")
    dates = pd.DataFrame({"d": pd.to_datetime(["2020-01-01"])})
    with pytest.raises(ModuleError, match="column 'd' is not numeric"):
        calc("d + 1", dates)


def test_calc_compares_a_text_column_with_text_in_quotes():
    df = pd.DataFrame(
        {
            "team": ["home", "away", None, "home"],
            "play side": pd.array(["left", "right", "left", None], dtype="string"),
            "kind": pd.Categorical(["a", "b", "a", "b"]),
            "n": [1.0, 2.0, 3.0, 4.0],
            "day": pd.to_datetime(["2020-01-01"] * 4),
        }
    )
    np.testing.assert_array_equal(calc('team == "home"', df), [1, 0, 0, 1])
    np.testing.assert_array_equal(calc('"home" != team', df), [0, 1, 1, 0])
    np.testing.assert_array_equal(calc('col("play side") == "left"', df), [1, 0, 1, 0])
    np.testing.assert_array_equal(calc('kind != "a"', df), [0, 1, 0, 1])
    np.testing.assert_array_equal(calc('where(team == "away", n, 0)', df), [0, 2, 0, 0])
    np.testing.assert_array_equal(calc('(team == "home") & (n > 1)', df), [0, 0, 0, 1])
    for text, match in [
        ('n == "1"', "column 'n' holds numbers; compare it with a number"),
        ('team < "home"', "compared with a column by == or !="),
        ('(n + 1) == "x"', "compared with a column by == or !="),
        ('nope == "x"', "unknown column 'nope'"),
        ("team == home", "column 'team' is not numeric"),
        ('day == "2020-01-01"', "column 'day' holds datetime64 values, not text"),
    ]:
        with pytest.raises(ModuleError, match=match):
            calc(text, df)


def test_calc_reads_a_yes_no_column_as_one_and_zero():
    flags = pd.DataFrame(
        {"yes": [True, False, True], "maybe": pd.array([True, None, False], dtype="boolean")}
    )
    assert calc("yes + 1", flags).tolist() == [2.0, 1.0, 2.0]
    np.testing.assert_array_equal(calc("yes + maybe", flags), [2, np.nan, 1])
    np.testing.assert_array_equal(calc('rowsum("*")', flags), [2, 0, 1])


def test_calc_refuses_what_is_not_arithmetic():
    for text, match in [
        ("__import__('os')", "unknown function '__import__'"),
        ("__import__('os').system('true')", "not allowed in an expression: attribute access"),
        ("a.__class__", "attribute access"),
        ("(1).real", "attribute access"),
        ("lambda: 1", "lambda"),
        ("[a for a in b]", "comprehension"),
        ("[1, 2]", "not allowed in an expression: List"),
        ("a[0]", "subscript"),
        ("a if b else 1", "if/else"),
        ("(x := 1)", "assignment"),
        ("'abc'", "only numbers"),
        ("'a' + 'b'", "only numbers"),
        ("f'{a}'", "formatted text"),
        ("abs(a)(b)", "calling the result"),
        ("a.abs()", "attribute access"),
        ("class + 1", r'col\("class"\)'),
        ("1st", r'col\("class"\)'),
        ("abs(*a)", "not allowed in an expression: [*]"),
        ("abs(a, b)", "takes 1 argument"),
        ("abs(x=a)", "no named arguments"),
        ("open('x')", "unknown function 'open'"),
        ("eval('1')", "unknown function 'eval'"),
        ("a % 2", "this operator"),
        ("a // 2", "this operator"),
        ("a ^ 2", "this operator"),
        ("True", "only numbers"),
        ("1e999", "too large"),
        ("a +", "cannot read the expression"),
        ("", "cannot read the expression"),
        ("a; b", "cannot read the expression"),
        ("a\x00", "cannot read the expression"),
    ]:
        with pytest.raises(ModuleError, match=match):
            calc(text)


def test_calc_bounds_the_length_the_depth_and_the_size_of_a_number():
    started = time.monotonic()
    assert np.isnan(calc("9 ** 9 ** 9")).all()  # a float power: no huge integer is built
    assert np.isnan(calc("10 ** 300 * 10 ** 300")).all()  # an overflow is empty
    assert time.monotonic() - started < 10
    with pytest.raises(ModuleError, match="longer than 1000"):
        expression.evaluate("1 + " * 300 + "1", calc_frame())
    np.testing.assert_array_equal(calc("(" * 150 + "a" + ")" * 150), calc_frame()["a"])
    with pytest.raises(ModuleError, match="cannot read the expression"):
        calc("(" * 250 + "a" + ")" * 250)
    with pytest.raises(ModuleError, match="cannot read the expression"):
        calc("(" * 499 + "a" + ")" * 499)
    # a deep or long stack of operators is refused quickly, never a crash of the process
    for deep in [
        "-" * 999 + "a",
        "~" * 999 + "a",
        "+".join(["a"] * 500)[:999],
        "abs(" * 150 + "a" + ")" * 150,
    ]:
        with pytest.raises(ModuleError, match="nested too deeply"):
            calc(deep)
    assert calc("+".join(["1"] * 50)).tolist() == [50.0] * 5  # a chain of 50 terms is fine


def test_calc_bounds_what_the_row_functions_read_before_reading_it(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 20)
    wide = pd.DataFrame({f"c{i}": [1.0, 2.0] for i in range(5)})
    assert calc('rowsum("*")', wide).tolist() == [5.0, 10.0]  # 2 rows x 5 columns
    assert calc('rowsum("*", "c*", "*0", "c0")', wide).tolist() == [5.0, 10.0]  # each read once
    with pytest.raises(ModuleError, match="reads 11 columns and values on each of 2 rows"):
        calc('rowsum("*", 1, 1, 1, 1, 1, 1)', wide)
    cheap = ", ".join(["a"] * 11)  # also a count of operands, not only of columns
    with pytest.raises(ModuleError, match="reads 11 columns"):
        calc(f"rowsum({cheap})", pd.DataFrame({"a": [1.0, 2.0]}))


def test_calc_repeated_patterns_are_read_once_and_the_operands_have_an_absolute_cap():
    started = time.monotonic()
    many = "rowsum(" + ",".join(['"*"'] * 245) + ")"
    nine = pd.DataFrame(np.ones((1, 9000)), columns=[f"c{i}" for i in range(9000)])
    assert calc(many, nine).tolist() == [9000.0]  # 9,000 columns, each read once
    wide = pd.DataFrame(np.ones((1, 20000)), columns=[f"c{i}" for i in range(20000)])
    with pytest.raises(ModuleError, match="more than 10000 columns and values"):
        calc(many, wide)
    with pytest.raises(ModuleError, match="more than 10000 columns and values"):
        calc("rowsum(" + ", ".join(f'"c{i}*"' for i in range(1, 60)) + ")", wide)
    assert time.monotonic() - started < 20


def test_calc_counts_the_arrays_a_nested_expression_holds_at_once(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 1000)
    df = pd.DataFrame({"a": np.arange(10.0)})
    right = "-a+(" * 99 + "a" + ")" * 99  # holds an array for each level while the right is run
    with pytest.raises(ModuleError, match="holds 101 columns of 10 values at once") as error:
        calc(right, df)
    assert "Keep fewer columns first (for example with the Slice columns" in str(error.value)
    left = "+".join(["a"] * 24)  # a hand-written sum holds three at most
    assert calc(left, df).tolist() == (df["a"] * 24).tolist()
    assert calc("a + (a + (a + a))", df).tolist() == (df["a"] * 4).tolist()
    assert calc('rowsum(a, "a", a * 2)', df).tolist() == (df["a"] * 4).tolist()


def test_calc_reads_a_name_in_full_width_with_one_pass_over_the_columns(monkeypatch):
    calls = []
    original = expression.unicodedata.normalize
    monkeypatch.setattr(
        expression.unicodedata,
        "normalize",
        lambda form, text: calls.append(1) or original(form, text),
    )
    df = pd.DataFrame(np.ones((2, 2000)), columns=["ａ", *[f"c{i}" for i in range(1999)]])
    assert calc("+".join(["ａ"] * 100), df).tolist() == [100.0, 100.0]
    assert len(calls) < 3000  # not once per reference and column: 200,000


def test_calc_matches_a_pattern_to_a_column_whose_label_is_not_text():
    df = pd.DataFrame({1: [1.0, 2.0], "x": [10.0, 20.0], 12: [100.0, 200.0]})
    values, _ = expression.evaluate('rowsum("1*") + col("x")', df)
    assert values.tolist() == [111.0, 222.0]


def test_calc_a_pattern_does_not_keep_its_columns(monkeypatch):
    kept = []
    original = expression._Evaluator.column

    def spy(self, name, keep=True):
        out = original(self, name, keep)
        kept.append(len(self.columns))
        return out

    monkeypatch.setattr(expression._Evaluator, "column", spy)
    wide = pd.DataFrame({f"c{i}": [1.0, 2.0] for i in range(5)})
    assert calc('rowsum("*")', wide).tolist() == [5.0, 10.0]
    assert max(kept) == 0


def test_calc_tells_how_many_rows_had_an_infinite_result():
    df = pd.DataFrame({"a": [1.0, 0.0, 2.0, 0.0, np.nan], "b": [0.0, 0.0, 4.0, 5.0, 0.0]})

    def notes(expression_text):
        module = get_builtin("calc")
        params = validate_args(module.params, {"name": "r", "expression": expression_text})
        return module.run(df, params, ModuleContext(None, None)).notes

    (note,) = notes("a / b")  # only row 0 is infinite: 0 / 0 and empty / 0 are empty, not infinite
    assert (note["kind"], note["rows_infinite"], note["rows"]) == ("calc_infinite", 1, 5)
    assert note["message"].startswith("1 of 5 rows have an infinite result")
    assert notes("a + b") == ()
    assert notes("where(b == 0, 0, a / b)") == ()  # the infinite step was not used
    assert notes("log(a)")[0]["rows_infinite"] == 2
    assert notes("1 / a + 1 / b")[0]["rows_infinite"] == 4  # rows 0, 1, 3 and 4
    module = get_builtin("calc")  # an infinite value in a column is empty, without a note
    params = validate_args(module.params, {"name": "r", "expression": "a + 1"})
    out = module.run(pd.DataFrame({"a": [np.inf, 1.0]}), params, ModuleContext(None, None))
    assert out.notes == () and np.isnan(out.df["r"][0])


def test_calc_refuses_a_missing_empty_or_existing_name():
    with pytest.raises(ModuleError, match="name the new column"):
        calc("1", name="  ")
    with pytest.raises(ModuleError, match="column 'a' already exists"):
        calc("1", name="a")
    with pytest.raises(ModuleError, match="column 'a' already exists"):
        calc("1", name=" a ")


def test_calc_and_lag_take_any_column_name_also_one_of_python_s_own():
    df = pd.DataFrame({"id1": [1, 2, 3], "id2": [1, 3, 3]})
    out, _ = run_op("calc", df, {"name": "self", "expression": "id1 == id2"})
    assert list(out.columns) == ["id1", "id2", "self"] and out["self"].tolist() == [1, 0, 1]
    kept, _ = run_op("rslice", out, {"row_conditions": "self == 0"})
    assert kept["id1"].tolist() == [2]
    added = frame_ops._with_column(df, "self", [7, 8, 9])  # on the frame itself, not a copy
    replaced = frame_ops._with_column(df, "id1", [0, 0, 0])
    assert list(df.columns) == ["id1", "id2"] and df["id1"].tolist() == [1, 2, 3]
    assert added["self"].tolist() == [7, 8, 9] and replaced["id1"].tolist() == [0, 0, 0]
    months = pd.DataFrame({"self": [1, 2, 3], "sales": [10.0, 20.0, 30.0]})
    out, _ = run_op("lag", months, {"time": "self", "columns": ["sales"]})
    assert out["sales_lag1"].fillna(-1).tolist() == [-1, 10.0, 20.0]
    assert out["self"].tolist() == [1, 2, 3]
    ranked, _ = run_op("rank", pd.DataFrame({"self": [3.0, 1.0, 2.0]}), {"column": "self"})
    assert list(ranked.columns) == ["self", "self_rank"]


def test_calc_is_refused_over_the_cell_cap(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 10)
    module = get_builtin("calc")
    with pytest.raises(ModuleError, match="10 cells"):
        module.run(
            expect(a=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0]),
            {"name": "b", "expression": "a"},
            ModuleContext(None, None),
        )


def test_calc_params_are_registered_and_validated():
    module = get_builtin("calc")
    assert module.kind == "frame" and module.name == "Add a calculated column"
    assert module.params["required"] == ["name", "expression"]
    described = module.params["properties"]["expression"]["description"]
    assert "rowsum" in described and "where" in described and len(described) < 450
    check_schema(module.params)
    with pytest.raises(ValueError):
        validate_args(module.params, {"name": "x"})
    with pytest.raises(ValueError):
        validate_args(module.params, {"name": "x", "expression": "1" * 1001})


# --- the output-size estimate runs before the result is built --------------------------------


def test_unpivot_refuses_a_column_kept_and_unpivoted_or_nothing_to_unpivot():
    df = pd.DataFrame({"id": [1], "a": [2]})
    with pytest.raises(ModuleError, match="both kept and unpivoted"):
        run_op("unpivot", df, {"keep": ["id"], "columns": ["id", "a"]})
    with pytest.raises(ModuleError, match="no column is left"):
        run_op("unpivot", df, {"keep": ["id", "a"]})
    with pytest.raises(ModuleError, match="all be different"):
        run_op("unpivot", df, {"keep": ["id"], "name": "id"})


def test_pivot_is_refused_before_it_is_built():
    import tracemalloc

    n = 13_000  # 13,000 x 13,001 cells would be over the 150 million cap
    df = pd.DataFrame(
        {
            "i": np.r_[np.arange(n), np.arange(n)],
            "c": np.r_[np.arange(n), np.arange(n)[::-1]],
            "v": 1.0,
        }
    )
    tracemalloc.start()
    started = time.monotonic()
    try:
        with pytest.raises(ModuleError, match="cells"):
            run_op("pivot", df, {"index": "i", "column": "c", "value": "v"})
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert time.monotonic() - started < 10 and peak < 50_000_000


def _pivot(df, **params):
    module = get_builtin("pivot")
    args = validate_args(module.params, {"index": "k", "column": "c", "value": "v", **params})
    return module.run(df.copy(), args, ModuleContext(None, None))


_PIVOT_ROWS = pd.DataFrame(
    {
        "k": [1, 1, 1, 2, 2, 3],
        "c": ["a", "a", "b", "a", "b", "b"],
        "v": [1.0, np.nan, 5.0, 2.0, 4.0, np.nan],
    }
)


@pytest.mark.parametrize("agg", ["sum", "mean", "min", "max", "count"])
def test_pivot_combines_the_rows_of_a_cell_as_pandas_does(agg):
    out = _pivot(_PIVOT_ROWS, agg=agg)
    want = _PIVOT_ROWS.pivot_table(index="k", columns="c", values="v", aggfunc=agg, dropna=False)
    cells = _PIVOT_ROWS.groupby(["k", "c"]).v.count().unstack()
    if agg == "sum":  # a cell with nothing to add up stays empty rather than 0
        want = want.where(cells > 0)
    if agg == "count":  # a cell with no row at all stays empty
        want = want.where(_PIVOT_ROWS.groupby(["k", "c"]).size().unstack().notna())
    assert out.df["k"].tolist() == [1, 2, 3]
    for c in ("a", "b"):
        assert out.df[c].tolist() == pytest.approx(want[c].tolist(), nan_ok=True)
    assert out.notes == ()


def test_pivot_keeps_the_first_value_by_default_and_says_which_cells_hold_more_values():
    rows = _PIVOT_ROWS.assign(v=[1.0, 9.0, 5.0, 2.0, 4.0, np.nan])  # (1, a) holds 1.0 and 9.0
    out = _pivot(rows)
    assert list(out.df.columns) == ["k", "a", "b"]
    assert out.df["a"].tolist() == pytest.approx([1.0, 2.0, np.nan], nan_ok=True)
    assert out.df["b"].tolist() == pytest.approx([5.0, 4.0, np.nan], nan_ok=True)
    (note,) = out.notes
    assert (note["kind"], note["cells_shared"], note["cells"]) == ("pivot_cells_shared", 1, 5)
    assert "agg" in note["message"] and "1 of 5 cells" in note["message"]
    assert "2 values" in note["message"]
    assert _pivot(rows, agg="first").notes == out.notes
    assert _pivot(rows, agg="sum").notes == ()
    # a second row whose value is empty holds no second value: there is nothing to lose
    assert _pivot(_PIVOT_ROWS).notes == ()
    assert _pivot(rows.drop_duplicates(["k", "c"])).notes == ()


def test_pivot_says_how_many_rows_with_an_empty_index_or_column_are_left_out():
    df = pd.DataFrame(
        {"k": [1, 2, 3, np.nan], "c": ["a", "a", None, "b"], "v": [1.0, 2.0, 3.0, 4.0]}
    )
    for agg in ("first", "sum"):
        out = _pivot(df, agg=agg)
        (note,) = out.notes
        assert (note["kind"], note["rows_left_out"], note["rows"]) == ("pivot_rows_left_out", 2, 4)
        assert note["index_values_lost"] == 1 and out.df["k"].tolist() == [1.0, 2.0]


def test_pivot_refuses_a_value_that_is_not_a_number_for_a_numeric_aggregate():
    df = pd.DataFrame({"k": [1, 1], "c": ["a", "a"], "v": ["x", "y"]})
    for agg in ("sum", "mean", "min", "max"):
        with pytest.raises(ModuleError, match="needs a numeric value column"):
            _pivot(df, agg=agg)
    assert _pivot(df, agg="count").df["a"].tolist() == [2]
    assert _pivot(df).df["a"].tolist() == ["x"]


def test_cor_of_too_many_columns_is_refused():
    wide = pd.DataFrame(np.zeros((3, 13_000)), columns=[f"c{i}" for i in range(13_000)])
    started = time.monotonic()
    with pytest.raises(ModuleError, match="cells"):
        run_op("cor", wide)
    assert time.monotonic() - started < 1.0


def test_tokenize_and_binds_are_refused_by_their_bounds(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 10)

    def run_op(op, df, params, other=None):  # no output check: only the estimate can refuse
        module = get_builtin(op)
        return module.run(df, validate_args(module.params, params), ModuleContext(other, None))

    with pytest.raises(ModuleError, match="10 cells"):
        run_op("tokenize", expect(t=["a b c d e f g h i j k"]), {"target_column": "t"})
    small = expect(a=[1, 2, 3], b=[1, 2, 3])
    with pytest.raises(ModuleError, match="10 cells"):
        run_op(
            "cbind",
            small,
            {"other_dataset_id": 1},
            other=expect(c=[1, 2, 3], d=[1, 2, 3], e=[1, 2, 3]),
        )
    with pytest.raises(ModuleError, match="10 cells"):
        run_op("rbind", small, {"other_dataset_id": 1}, other=small)
    with pytest.raises(ModuleError, match="10 cells"):
        run_op("concat", small, {"other_dataset_id": 1, "axis": 0}, other=small)


def test_a_large_cslice_passes_the_default_cap():
    big = pd.DataFrame(np.zeros((100_000, 20)), columns=[f"c{i}" for i in range(20)])
    out, _ = run_op("cslice", big, {"columns": ["c1", "c2"]})
    assert out.shape == (100_000, 2)
    assert validate_output(big).shape == (100_000, 20)


# --- low-rank size and submit id types --------------------------------------------------------


@pytest.mark.parametrize("method", ["svd", "nmf"])
def test_lowrank_components_are_limited_by_the_rows_too(method):
    with pytest.raises(ModuleError, match="at most 1"):
        run_op(
            "lowrank_train",
            expect(a=[1.0], b=[2.0], c=[3.0]),
            {"method": method, "n_components": 2},
        )


def test_lag_reads_the_value_at_an_earlier_time_not_the_row_before():
    # shop 1 has no row at month 3: the lag of month 4 is empty, not month 2's value
    df = pd.DataFrame(
        {
            "shop": [1, 1, 1, 2, 2, 2],
            "month": [1, 2, 4, 1, 2, 3],
            "sales": [10.0, 20.0, 40.0, 1.0, 2.0, 3.0],
        }
    )
    out, _ = run_op(
        "lag", df, {"time": "month", "by": ["shop"], "columns": ["sales"], "lags": "1,2"}
    )
    assert list(out.columns) == ["shop", "month", "sales", "sales_lag1", "sales_lag2"]
    assert list(out["sales_lag1"].fillna(-1)) == [-1, 10.0, -1, -1, 1.0, 2.0]
    assert list(out["sales_lag2"].fillna(-1)) == [-1, -1, 20.0, -1, -1, 1.0]
    assert list(out["sales"]) == [10.0, 20.0, 40.0, 1.0, 2.0, 3.0]  # rows and order are kept


def test_lag_reduces_the_rows_of_a_group_and_time_to_one_value_first():
    # by "item" only: the mean (or sum) of the item over its shops at the earlier time
    df = pd.DataFrame(
        {
            "item": [7, 7, 7, 7, 9],
            "shop": [1, 2, 1, 2, 1],
            "month": [1, 1, 2, 2, 2],
            "n": [2.0, 4.0, 5.0, 7.0, 1.0],
        }
    )
    mean, _ = run_op("lag", df, {"time": "month", "by": ["item"], "columns": ["n"]})
    assert list(mean["n_lag1"].fillna(-1)) == [-1, -1, 3.0, 3.0, -1]
    total, _ = run_op("lag", df, {"time": "month", "by": ["item"], "columns": ["n"], "how": "sum"})
    assert list(total["n_lag1"].fillna(-1)) == [-1, -1, 6.0, 6.0, -1]
    assert len(mean) == len(df)  # a row is never multiplied


def test_lag_without_a_group_lags_the_whole_frame_and_names_do_not_collide():
    df = pd.DataFrame({"t": [1, 2, 3], "v": [1.0, 2.0, 3.0], "v_lag1": ["a", "b", "c"]})
    out, _ = run_op("lag", df, {"time": "t", "columns": ["v"]})
    assert list(out.columns) == ["t", "v", "v_lag1", "v_lag1_2"]
    assert list(out["v_lag1_2"].fillna(-1)) == [-1, 1.0, 2.0]


def test_lag_leaves_a_missing_time_or_group_empty_and_refuses_unclear_input():
    df = pd.DataFrame(
        {"g": [1, 1, None], "t": [1.0, 2.0, np.nan], "v": [5.0, 6.0, 7.0], "half": [0.5, 1.0, 1.5]}
    )
    out, _ = run_op("lag", df, {"time": "t", "by": ["g"], "columns": ["v"]})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 5.0, -1]
    for params, message in (
        ({"time": "t", "columns": []}, "name the columns"),
        ({"time": "t", "columns": ["g"], "by": ["g"]}, "only the time or the by"),
        ({"time": "t", "by": ["t"], "columns": ["v"]}, "cannot include the time"),
        ({"time": "t", "columns": ["v"], "lags": "0"}, "at least 1"),
        ({"time": "t", "columns": ["v"], "lags": "x"}, "separated by commas"),
        ({"time": "zz", "columns": ["v"]}, "unknown column 'zz'"),
        ({"time": "half", "columns": ["v"]}, "whole numbers"),
    ):
        with pytest.raises(ModuleError, match=message):
            run_op("lag", df, params)
    names = pd.DataFrame({"t": [1, 2], "s": ["a", "b"]})
    with pytest.raises(ModuleError, match="is not numeric"):
        run_op("lag", names, {"time": "t", "columns": ["s"]})


def test_rolling_takes_the_rows_before_in_the_order_of_a_column_within_a_group():
    # the rows are not in time order in the file; the window is the rows before in time order
    df = pd.DataFrame(
        {
            "g": [1, 1, 1, 1, 2, 2],
            "t": [3.5, 1.5, 2.5, 4.5, 1.0, 2.0],
            "v": [30.0, 10.0, 20.0, 40.0, 1.0, 2.0],
        }
    )
    out, _ = run_op(
        "rolling",
        df,
        {"order": "t", "by": ["g"], "columns": ["v"], "window": 2, "stats": "mean,max"},
    )
    assert list(out.columns) == ["g", "t", "v", "v_before2_mean", "v_before2_max"]
    assert list(out["v"]) == [30.0, 10.0, 20.0, 40.0, 1.0, 2.0]  # the rows stay where they were
    assert list(out["v_before2_mean"].fillna(-1)) == [15.0, -1, 10.0, 25.0, -1, 1.0]
    assert list(out["v_before2_max"].fillna(-1)) == [20.0, -1, 10.0, 30.0, -1, 1.0]


def test_rolling_summarizes_the_order_column_itself_as_the_order_of_the_rows_before():
    # the time of the row before: what the time since the previous event is made from
    df = pd.DataFrame({"g": [1, 1, 1, 1, 2], "t": [30, 10, 20, 30, 5], "v": [3, 1, 2, 4, 9]})
    params = {"order": "t", "by": ["g"], "columns": ["t"], "window": 1, "stats": "max"}
    out, _ = run_op("rolling", df, params)
    assert list(out.columns) == ["g", "t", "v", "t_before1_max"]
    # the two rows of time 30 both read time 20, not each other
    assert list(out["t_before1_max"].fillna(-1)) == [20, -1, 10, 20, -1]
    # named with other columns, it is summarized with them
    both, _ = run_op("rolling", df, {**params, "columns": ["t", "v"]})
    assert list(both.columns) == ["g", "t", "v", "t_before1_max", "v_before1_max"]
    with pytest.raises(ModuleError, match="only the by columns"):
        run_op("rolling", df, {**params, "columns": ["g"]})
    # an order column of dates is not summarized: it is left out of the columns
    dates = df.assign(t=["2015-07-03", "2015-07-01", "2015-07-02", "2015-07-03", "2015-07-01"])
    dated, _ = run_op("rolling", dates, {**params, "columns": ["t", "v"]})
    assert list(dated.columns) == ["g", "t", "v", "v_before1_max"]
    with pytest.raises(ModuleError, match="an order column of dates"):
        run_op("rolling", dates, params)


def test_rolling_sums_and_counts_all_the_rows_before_with_a_window_wider_than_the_group():
    df = pd.DataFrame(
        {
            "g": [1, 1, 1, 1, 2, 2],
            "t": [3, 1, 2, 4, 1, 2],
            "v": [30.0, 10.0, 20.0, 40.0, 1.0, 2.0],
        }
    )
    out, _ = run_op(
        "rolling",
        df,
        {"order": "t", "by": ["g"], "columns": ["v"], "window": 1_000_000, "stats": "sum,count"},
    )
    assert list(out.columns) == ["g", "t", "v", "v_before1000000_sum", "v_before1000000_count"]
    # a running total of the rows before, per group, in the order of t
    assert list(out["v_before1000000_sum"].fillna(-1)) == [30.0, -1, 10.0, 60.0, -1, 1.0]
    assert list(out["v_before1000000_count"].fillna(-1)) == [2, -1, 1, 3, -1, 1]


def test_rolling_around_includes_the_row_itself_and_is_shorter_at_the_edges():
    values = pd.Series([1.0, 4.0, 2.0, 8.0, 5.0, 7.0])
    df = pd.DataFrame({"t": range(6), "v": values})
    out, _ = run_op(
        "rolling",
        df,
        {"order": "t", "columns": ["v"], "window": 3, "side": "around", "stats": "mean,std,min"},
    )
    expected = values.rolling(3, center=True, min_periods=1)
    np.testing.assert_allclose(out["v_around3_mean"], expected.mean())
    np.testing.assert_allclose(out["v_around3_std"], expected.std(), equal_nan=True)
    np.testing.assert_allclose(out["v_around3_min"], expected.min())


def test_rolling_after_takes_the_rows_later_in_the_order_and_not_the_row_itself():
    df = pd.DataFrame({"t": range(6), "g": [0, 0, 0, 1, 1, 1], "v": [1.0, 4.0, 2.0, 8.0, 5.0, 7.0]})
    out, _ = run_op(
        "rolling",
        df,
        {
            "order": "t",
            "by": ["g"],
            "columns": ["v"],
            "window": 2,
            "side": "after",
            "stats": "mean,count",
        },
    )
    assert list(out.columns[-2:]) == ["v_after2_mean", "v_after2_count"]
    # the next two rows of the group; the last row of a group has none
    expected = [3.0, 2.0, np.nan, 6.0, 7.0, np.nan]
    np.testing.assert_allclose(out["v_after2_mean"].to_numpy(), expected, equal_nan=True)
    np.testing.assert_allclose(
        out["v_after2_count"].to_numpy(), [2, 1, np.nan, 2, 1, np.nan], equal_nan=True
    )
    # rows of one order do not read each other: both rows of order 1 read the first row after them
    tied = pd.DataFrame({"t": [1, 1, 2, 2], "v": [1.0, 3.0, 10.0, 20.0]})
    out, _ = run_op("rolling", tied, {"order": "t", "columns": ["v"], "window": 1, "side": "after"})
    np.testing.assert_allclose(out["v_after1_mean"], [10.0, 10.0, np.nan, np.nan], equal_nan=True)


def test_rolling_leaves_a_row_without_an_order_empty_and_out_of_the_windows():
    df = pd.DataFrame({"t": [1.0, None, 2.0, 3.0], "v": [1.0, 100.0, 2.0, 3.0]})
    out, _ = run_op("rolling", df, {"order": "t", "columns": ["v"], "window": 2})
    assert list(out["v_before2_mean"].fillna(-1)) == [-1, -1, 1.0, 1.5]


def test_rolling_reads_dates_in_any_form_and_rows_of_one_order_do_not_read_each_other():
    dates = ["2015-07-02", "2015-07-01", "2015-07-02", "2015-07-03"]
    df = pd.DataFrame({"day": dates, "v": [2.0, 1.0, 3.0, 4.0]})
    params = {"order": "day", "columns": ["v"], "window": 2}
    out, _ = run_op("rolling", df, params)
    # the two rows of 07-02 read only 07-01, not each other; 07-03 reads both of them
    assert list(out["v_before2_mean"].fillna(-1)) == [1.0, -1, 1.0, 2.5]
    assert list(out["day"]) == dates
    # the same dates as timestamps, as date objects (a CSV import) and far in the future
    for day in (
        pd.to_datetime(dates),
        [datetime.date.fromisoformat(d) for d in dates],
        [datetime.datetime.fromisoformat(d) for d in dates],
    ):
        again, _ = run_op("rolling", df.assign(day=pd.Series(day, dtype=object)), params)
        assert list(again["v_before2_mean"].fillna(-1)) == list(out["v_before2_mean"].fillna(-1))
    far = pd.Series([datetime.date(9999, 12, 31), datetime.date(2015, 7, 1)], dtype=object)
    ahead, _ = run_op("rolling", pd.DataFrame({"day": far, "v": [2.0, 1.0]}), params)
    assert list(ahead["v_before2_mean"].fillna(-1)) == [1.0, -1]
    around, _ = run_op("rolling", df, {**params, "window": 3, "side": "around"})
    assert list(around["v_around3_mean"]) == [2.0, 1.5, 3.0, 3.5]  # around reads the tied rows


def test_rolling_matches_a_window_per_group_on_messy_data():
    rng = np.random.default_rng(3)
    n = 400
    df = pd.DataFrame(
        {
            "g": rng.integers(0, 5, n).astype(float),
            "h": rng.choice(["a", "b"], n),
            "t": rng.permutation(n).astype(float),
            "v": rng.normal(size=n),
        }
    )
    df.loc[rng.choice(n, 20), "g"] = np.nan  # no group: empty values
    df.loc[rng.choice(n, 20), "t"] = np.nan  # no order: empty values, outside every window
    df.loc[rng.choice(n, 40), "v"] = np.nan
    for side, window in (("before", 4), ("around", 5), ("around", 1_001), ("after", 4)):
        out, _ = run_op(
            "rolling",
            df.set_axis(rng.permutation(n)),  # a shuffled index must not matter
            {
                "order": "t",
                "by": ["g", "h"],
                "columns": ["v"],
                "window": window,
                "side": side,
                "stats": "mean,std,min,max",
            },
        )
        expected = pd.DataFrame(np.nan, index=range(n), columns=["mean", "std", "min", "max"])
        usable = df.dropna(subset=["g", "t"])
        for _, part in usable.groupby(["g", "h"]):
            part = part.sort_values("t")
            values = part["v"]
            if side == "before":
                rolled = values.shift(1).rolling(window, min_periods=1)
            elif side == "after":  # the same on the rows read backwards
                rolled = values.iloc[::-1].shift(1).rolling(window, min_periods=1)
            else:
                rolled = values.rolling(window, center=True, min_periods=1)
            for stat in expected.columns:
                expected.loc[part.index, stat] = getattr(rolled, stat)()
        for stat in expected.columns:
            np.testing.assert_allclose(
                out[f"v_{side}{window}_{stat}"].to_numpy(),
                expected[stat].to_numpy(),
                equal_nan=True,
            )


def test_rolling_works_on_nullable_columns_and_an_empty_frame():
    df = pd.DataFrame(
        {
            "t": pd.array([3, 1, None, 2], dtype="Int64"),
            "v": pd.array([3, 1, 9, None], dtype="Int64"),
        }
    )
    out, _ = run_op("rolling", df, {"order": "t", "columns": ["v"], "window": 2})
    assert list(out["v_before2_mean"].fillna(-1)) == [1.0, -1, -1, 1.0]
    empty, _ = run_op("rolling", df.iloc[:0], {"order": "t", "columns": ["v"], "window": 3})
    assert list(empty.columns) == ["t", "v", "v_before3_mean"] and len(empty) == 0


def test_rolling_by_span_counts_the_range_of_the_order_not_the_rows():
    # the readings come every 0.1 but two are missing: a span of 0.3 holds fewer rows there
    t = np.round(np.arange(10) * 0.1, 1)
    df = pd.DataFrame({"t": t, "v": np.arange(10.0)}).drop(index=[3, 4]).reset_index(drop=True)
    out, _ = run_op("rolling", df, {"order": "t", "columns": ["v"], "span": 0.3})
    assert list(out.columns) == ["t", "v", "v_before_span0.3_mean"]
    # the readings from 0.3 before up to, not including, the row's own; the edge is in even though
    # 0.5 - 0.3 is not 0.2 exactly
    expected = [-1, 0.0, 0.5, 2.0, 5.0, 5.5, 6.0, 7.0]
    assert list(out["v_before_span0.3_mean"].fillna(-1)) == expected
    around, _ = run_op(
        "rolling", df, {"order": "t", "columns": ["v"], "span": 0.2, "side": "around"}
    )
    # within 0.1 either side, itself included: t=0.5 sees 0.5 and 0.6, not 0.2
    assert around["v_around_span0.2_mean"].iloc[3] == 5.5


def test_rolling_by_span_matches_the_rows_when_the_readings_are_evenly_spaced():
    rng = np.random.default_rng(1)
    n = 300
    df = pd.DataFrame(
        {"t": np.arange(n) * 0.0001, "g": np.arange(n) // 100, "v": rng.normal(size=n)}
    )
    for side, rows, span in (("before", 5, 0.0005), ("around", 11, 0.0011)):
        by_rows, _ = run_op(
            "rolling",
            df,
            {"order": "t", "by": ["g"], "columns": ["v"], "window": rows, "side": side},
        )
        by_span, _ = run_op(
            "rolling", df, {"order": "t", "by": ["g"], "columns": ["v"], "span": span, "side": side}
        )
        np.testing.assert_allclose(
            by_span.iloc[:, -1].to_numpy(), by_rows.iloc[:, -1].to_numpy(), equal_nan=True
        )


def test_rolling_by_span_matches_a_brute_force_range_on_messy_data():
    rng = np.random.default_rng(5)
    n = 500
    df = pd.DataFrame(
        {
            "g": rng.integers(0, 4, n).astype(float),
            "h": rng.choice(["a", "b"], n),
            "t": rng.integers(0, 60, n).astype(float),  # ties and gaps
            "v": rng.normal(size=n),
        }
    )
    df.loc[rng.choice(n, 15), "g"] = np.nan
    df.loc[rng.choice(n, 15), "t"] = np.nan
    for side, span in (("before", 7.0), ("around", 8.0), ("after", 7.0)):
        out, _ = run_op(
            "rolling",
            df,
            {
                "order": "t",
                "by": ["g", "h"],
                "columns": ["v"],
                "span": span,
                "side": side,
                "stats": "mean,max",
            },
        )
        for stat in ("mean", "max"):
            expected = np.full(n, np.nan)
            for i, row in df.iterrows():
                if np.isnan(row["g"]) or np.isnan(row["t"]):
                    continue
                part = df[(df["g"] == row["g"]) & (df["h"] == row["h"]) & df["t"].notna()]
                if side == "before":
                    part = part[(part["t"] >= row["t"] - span) & (part["t"] < row["t"])]
                elif side == "after":
                    part = part[(part["t"] > row["t"]) & (part["t"] <= row["t"] + span)]
                else:
                    part = part[(part["t"] - row["t"]).abs() <= span / 2]
                if len(part):
                    expected[i] = getattr(part["v"], stat)()
            np.testing.assert_allclose(
                out[f"v_{side}_span{span:g}_{stat}"].to_numpy(), expected, equal_nan=True
            )


def test_span_and_step_allow_for_the_coarse_floats_of_large_times():
    # epoch seconds with a reading every millisecond: neighbours are 0.00099993 or 0.00100017 apart
    t = 1.7e9 + np.arange(6) * 0.001
    df = pd.DataFrame({"t": t, "v": np.arange(6.0)})
    out, _ = run_op("rolling", df, {"order": "t", "columns": ["v"], "span": 0.001})
    assert list(out["v_before_span0.001_mean"].fillna(-1)) == [-1, 0, 1, 2, 3, 4]
    out, _ = run_op("lag", df, {"time": "t", "columns": ["v"], "step": 0.001})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 0, 1, 2, 3, 4]
    # nanoseconds as whole numbers are compared exactly, not as floats
    ns = pd.DataFrame(
        {"t": 1_700_000_000_000_000_123 + np.arange(4) * 10_000_000, "v": [1.0, 2, 3, 4]}
    )
    out, _ = run_op("lag", ns, {"time": "t", "columns": ["v"], "step": 10_000_000})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 1.0, 2.0, 3.0]


def test_lag_step_does_not_merge_different_times_and_refuses_a_step_too_small():
    big = pd.DataFrame({"t": [0, 1, 10_000_000], "v": [1.0, 2.0, 3.0]})
    with pytest.raises(ModuleError, match="whole number of steps"):
        run_op("lag", big, {"time": "t", "columns": ["v"], "step": 1e7})
    with pytest.raises(ModuleError, match="too many steps"):
        run_op("lag", big.iloc[:2], {"time": "t", "columns": ["v"], "step": 1e-20})
    span = pd.DataFrame({"t": [0.0, 1.0], "v": [1.0, 2.0]})
    out, _ = run_op("rolling", span, {"order": "t", "columns": ["v"], "span": 0.00005})
    assert "v_before_span0.00005_mean" in out.columns


def test_rolling_window_bounds_never_go_back_between_groups_and_orders():
    # pandas' windowed statistics are wrong if the first or last row of a window moves back
    from fione.modules import frame_ops

    rng = np.random.default_rng(9)
    for _ in range(300):
        n = int(rng.integers(0, 40))
        groups = np.sort(rng.integers(0, 5, n))
        order = rng.integers(0, 12, n).astype(float)
        order[rng.random(n) < 0.15] = np.nan  # a missing order sorts last in its group
        order = (
            pd.Series(order)
            .groupby(groups)
            .transform(lambda part: part.sort_values(na_position="last").to_numpy())
            .to_numpy()
        )
        for window, span, side in (
            (3, 0, "before"),
            (3, 0, "around"),
            (3, 0, "after"),
            (0, 4.0, "before"),
            (0, 5.0, "around"),
            (0, 4.0, "after"),
        ):
            start, end = frame_ops._window_rows(groups, order, order, window, span, side)
            assert (np.diff(start) >= 0).all() and (np.diff(end) >= 0).all()
            assert (start <= end).all() and (start >= 0).all() and (end <= n).all()


def test_lag_reads_times_a_step_apart_and_refuses_the_others():
    # readings every 0.0001 (float noise included) and Monday dates a week apart
    t = np.arange(6) * 0.0001 + 0.00005
    df = pd.DataFrame({"t": t, "v": np.arange(6.0)}).drop(index=[3])
    out, _ = run_op("lag", df, {"time": "t", "columns": ["v"], "lags": "1,2", "step": 0.0001})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 0.0, 1.0, -1, 4.0]
    assert list(out["v_lag2"].fillna(-1)) == [-1, -1, 0.0, 2.0, -1]
    weeks = pd.DataFrame({"d": ["2015-07-06", "2015-07-13", "2015-07-27"], "v": [1.0, 2.0, 4.0]})
    out, _ = run_op("lag", weeks, {"time": "d", "columns": ["v"], "step": 7})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 1.0, -1]
    with pytest.raises(ModuleError, match="whole number of steps"):
        run_op("lag", df, {"time": "t", "columns": ["v"], "step": 0.0003})
    with pytest.raises(ModuleError, match="whole numbers or dates .*step"):
        run_op("lag", df, {"time": "t", "columns": ["v"]})
    with pytest.raises(ModuleError, match="above 0"):
        run_op("lag", df, {"time": "t", "columns": ["v"], "step": 0})


def test_rolling_refuses_unclear_input():
    df = pd.DataFrame(
        {
            "t": [1, 2, 3],
            "g": [1, 1, 1],
            "v": [1.0, 2.0, 3.0],
            "s": ["a", "b", "c"],
            "b": [True, False, True],
        }
    )
    base = {"order": "t", "columns": ["v"], "window": 3}
    for params, message in (
        ({**base, "window": 4, "side": "around"}, "odd number"),
        ({**base, "window": 0}, "a window .* or a span"),
        ({**base, "span": 2.0}, "a window .* or a span"),
        ({**base, "stats": "median"}, "stats must name"),
        ({**base, "columns": ["s"]}, "not numeric"),
        ({**base, "order": "s"}, "year-month-day"),
        ({**base, "order": "b"}, "numbers or dates"),
        ({**base, "by": ["t"]}, "by cannot include the order"),
        ({"order": "t", "columns": []}, "name the columns"),
    ):
        with pytest.raises(ModuleError, match=message):
            run_op("rolling", df, params)


def test_lag_sum_keeps_an_all_missing_group_empty():
    df = pd.DataFrame({"g": ["a", "a", "a"], "t": [1, 2, 3], "v": [5.0, np.nan, np.nan]})
    out, _ = run_op("lag", df, {"time": "t", "by": ["g"], "columns": ["v"], "how": "sum"})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 5.0, -1]  # not 0.0 for an empty time 2


def test_lag_does_not_wrap_a_narrow_integer_time_and_keeps_its_type():
    df = pd.DataFrame({"t": np.array([250, 4], dtype="uint8"), "v": [1.0, 2.0]})
    out, _ = run_op("lag", df, {"time": "t", "columns": ["v"], "lags": "10"})
    assert list(out["v_lag10"].fillna(-1)) == [-1, -1]  # 250 + 10 is 260, not 4
    assert out["t"].dtype == np.dtype("uint8") and list(out["t"]) == [250, 4]
    nullable = pd.DataFrame({"t": pd.array([1, 2, None], dtype="Int8"), "v": [1.0, 2.0, 3.0]})
    out, _ = run_op("lag", nullable, {"time": "t", "columns": ["v"]})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 1.0, -1]


def test_lag_refuses_a_time_of_booleans_and_a_column_named_twice():
    df = pd.DataFrame({"g": [1, 2], "t": [True, False], "v": [1.0, 2.0]})
    with pytest.raises(ModuleError, match="whole numbers"):
        run_op("lag", df, {"time": "t", "columns": ["v"]})
    ok = df.assign(t=[1, 2])
    with pytest.raises(ModuleError, match="twice"):
        run_op("lag", ok, {"time": "t", "by": ["g", "g"], "columns": ["v"]})
    with pytest.raises(ModuleError, match="twice"):
        run_op("lag", ok, {"time": "t", "columns": ["v", "v"]})


def test_lag_counts_the_steps_of_a_date_column_in_days():
    # shop 1 has no row on the 3rd: the lag of the 4th is empty; the dates come back as given
    dates = ["2015-07-01", "2015-07-02", "2015-07-04", "2015-07-01", "2015-07-02"]
    df = pd.DataFrame(
        {"shop": [1, 1, 1, 2, 2], "day": pd.to_datetime(dates), "sales": [10.0, 20.0, 40, 1, 2]}
    )
    params = {"time": "day", "by": ["shop"], "columns": ["sales"], "lags": "1,3"}
    out, _ = run_op("lag", df, params)
    assert list(out["sales_lag1"].fillna(-1)) == [-1, 10.0, -1, -1, 1.0]
    assert list(out["sales_lag3"].fillna(-1)) == [-1, -1, 10.0, -1, -1]
    assert out["day"].dtype == df["day"].dtype and list(out["day"]) == list(df["day"])
    as_text, _ = run_op("lag", df.assign(day=dates), params)  # text a date can be read from
    assert list(as_text["sales_lag1"].fillna(-1)) == list(out["sales_lag1"].fillna(-1))
    assert list(as_text["day"]) == dates
    # a timezone changes nothing
    zoned = df.assign(day=df["day"].dt.tz_localize("Asia/Tokyo"))
    assert list(run_op("lag", zoned, params)[0]["sales_lag1"].fillna(-1)) == [-1, 10.0, -1, -1, 1.0]
    # a month boundary is one day too; a missing date has no lag
    jump = pd.DataFrame(
        {"day": pd.to_datetime(["2015-06-30", "2015-07-01", None]), "v": [1.0, 2.0, 3.0]}
    )
    out, _ = run_op("lag", jump, {"time": "day", "columns": ["v"]})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 1.0, -1]


def test_lag_refuses_a_date_with_a_time_of_day_and_text_that_is_not_a_date():
    stamps = [pd.Timestamp("2015-07-01 06:00"), pd.Timestamp("2015-07-02")]
    df = pd.DataFrame({"t": stamps, "v": [1.0, 2.0]})
    with pytest.raises(ModuleError, match="time of day"):
        run_op("lag", df, {"time": "t", "columns": ["v"]})
    with pytest.raises(ModuleError, match="year-month-day"):
        run_op("lag", df.assign(t=["x", "y"]), {"time": "t", "columns": ["v"]})


def test_lag_does_not_read_numbers_held_as_text_or_objects_as_dates():
    for values, message in (
        (["1", "2", "3"], "year-month-day"),
        (["201501", "201502", "201503"], "year-month-day"),
        (pd.Series([1, 2, 3], dtype=object), "whole numbers or dates"),
    ):
        df = pd.DataFrame({"t": values, "v": [1.0, 2.0, 3.0]})
        with pytest.raises(ModuleError, match=message):
            run_op("lag", df, {"time": "t", "columns": ["v"]})
    compact = pd.DataFrame({"t": ["20150701", "20150702"], "v": [1.0, 2.0]})  # a date, read as one
    out, _ = run_op("lag", compact, {"time": "t", "columns": ["v"]})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 1.0]


def test_lag_refuses_text_that_a_date_reader_would_take_for_other_days():
    # a month, a year, a quarter or a day-first date would give lags that are empty without a word
    for values in (
        ["2015-01", "2015-02", "2015-03"],
        ["2015", "2016", "2017"],
        ["2015Q1", "2015Q2", "2015Q3"],
        ["01/07/2015", "02/07/2015", "13/07/2015"],
    ):
        df = pd.DataFrame({"t": values, "v": [1.0, 2.0, 3.0]})
        with pytest.raises(ModuleError, match="year-month-day"):
            run_op("lag", df, {"time": "t", "columns": ["v"]})
    mixed = pd.DataFrame(
        {"t": ["2015-07-01T00:00+09:00", "2015-07-02T00:00+00:00"], "v": [1.0, 2.0]}
    )
    with pytest.raises(ModuleError, match="cannot be read in one format"):
        run_op("lag", mixed, {"time": "t", "columns": ["v"]})


def test_lag_reads_dates_far_from_1970():
    # 9999-12-31 is a usual "no end date"; it must not fail the job (nanoseconds stop at 2262)
    far = pd.DataFrame(
        {
            "t": [
                datetime.date(2015, 7, 1),
                datetime.date(2015, 7, 2),
                datetime.date(9999, 12, 31),
            ],
            "v": [1.0, 2.0, 3.0],
        }
    )
    out, _ = run_op("lag", far, {"time": "t", "columns": ["v"]})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 1.0, -1]
    old = pd.DataFrame({"t": ["1500-01-01", "1500-01-02"], "v": [1.0, 2.0]})
    out, _ = run_op("lag", old, {"time": "t", "columns": ["v"]})
    assert list(out["v_lag1"].fillna(-1)) == [-1, 1.0]


def _lag_notes(df):
    module = get_builtin("lag")
    params = {"time": "month", "by": ["shop"], "columns": ["sales"], "lags": "1"}
    return module.run(
        df.copy(), validate_args(module.params, params), ModuleContext(None, None)
    ).notes


def test_lag_says_so_when_it_is_empty_nearly_everywhere():
    months = pd.date_range("2023-01-01", periods=12, freq="MS").strftime("%Y-%m-%d")
    df = pd.DataFrame({"shop": [1] * 12, "month": months, "sales": np.arange(12.0)})
    notes = _lag_notes(df)
    assert [n["kind"] for n in notes] == ["lag_empty"]
    assert notes[0]["column"] == "sales_lag1" and "month number" in notes[0]["message"]
    assert _lag_notes(df.assign(month=range(12))) == ()


def test_lag_note_names_the_new_column_when_the_name_is_taken():
    months = pd.date_range("2023-01-01", periods=12, freq="MS").strftime("%Y-%m-%d")
    df = pd.DataFrame(
        {"shop": [1] * 12, "month": months, "sales": np.arange(12.0), "sales_lag1": 0.0}
    )
    notes = _lag_notes(df)
    assert [n["column"] for n in notes] == ["sales_lag1_2"]


# --- rank --------------------------------------------------------------------------------------

_RANK_ROWS = pd.DataFrame(
    {
        "g": ["a", "a", "a", "a", "b", "b", "c", None],
        "v": [3.0, 1.0, 3.0, np.nan, 5.0, 5.0, 2.0, 9.0],
    }
)


def test_rank_percent_matches_pandas_min_rank_within_groups():
    out, _ = run_op("rank", _RANK_ROWS, {"column": "v", "by": ["g"]})
    want = _RANK_ROWS.groupby("g").v.rank(method="min", pct=True)
    pd.testing.assert_series_equal(out["v_rank"], want.rename("v_rank"))
    # the tied 3s share the smallest rank of the tie: (1 smaller + 1) of 3 values
    assert out["v_rank"].iloc[0] == out["v_rank"].iloc[2] == pytest.approx(2 / 3)
    assert out["v_rank"].iloc[1] == pytest.approx(1 / 3)
    assert np.isnan(out["v_rank"].iloc[3])
    assert out["v_rank"].iloc[4] == out["v_rank"].iloc[5] == 0.5  # tied 5s
    assert out["v_rank"].iloc[6] == 1.0  # a group of one
    assert np.isnan(out["v_rank"].iloc[7])  # no group value
    assert list(out.columns) == ["g", "v", "v_rank"]


def test_rank_without_by_ranks_all_rows_and_leaves_missing_missing():
    df = pd.DataFrame({"v": [10.0, np.nan, 30.0, 20.0, 20.0]})
    out, _ = run_op("rank", df, {"column": "v"})
    assert out["v_rank"].iloc[[0, 2, 3, 4]].tolist() == [0.25, 1.0, 0.5, 0.5]
    assert np.isnan(out["v_rank"].iloc[1])
    pd.testing.assert_series_equal(
        out["v_rank"], df.v.rank(method="min", pct=True).rename("v_rank")
    )


def test_rank_dense_counts_distinct_smaller_values():
    out, _ = run_op("rank", _RANK_ROWS, {"column": "v", "by": ["g"], "how": "dense"})
    want = _RANK_ROWS.groupby("g").v.rank(method="dense")
    pd.testing.assert_series_equal(out["v_dense_rank"], want.rename("v_dense_rank"))
    assert out["v_dense_rank"].iloc[:3].tolist() == [2.0, 1.0, 2.0]


def test_rank_among_ranks_the_group_means_inside_each_by_group():
    df = pd.DataFrame(
        {
            "match": ["m1"] * 5 + ["m2"] * 3,
            "team": ["x", "x", "y", "z", "z", "x", "x", "y"],
            "v": [1.0, 3.0, 1.0, 9.0, np.nan, 5.0, 5.0, 5.0],
        }
    )
    out, _ = run_op("rank", df, {"column": "v", "by": ["match"], "among": "team"})
    # m1: means x=2, y=1, z=9 -> ranks 2/3, 1/3, 1; m2: x=5, y=5 tie -> 1/2 each
    want = [2 / 3, 2 / 3, 1 / 3, 1.0, 1.0, 0.5, 0.5, 0.5]
    assert out["v_rank"].tolist() == pytest.approx(want)
    dense, _ = run_op("rank", df, {"column": "v", "by": ["match"], "among": "team", "how": "dense"})
    assert dense["v_dense_rank"].tolist() == [2, 2, 1, 3, 3, 1, 1, 1]
    alone, _ = run_op("rank", df, {"column": "v", "among": "team"})  # means x=3.5, y=3, z=9
    assert alone["v_rank"].tolist() == pytest.approx(
        [2 / 3, 2 / 3, 1 / 3, 1, 1, 2 / 3, 2 / 3, 1 / 3]
    )


def test_rank_among_leaves_a_group_without_values_or_a_missing_group_empty():
    df = pd.DataFrame({"g": ["a"] * 4, "t": ["x", "y", "y", None], "v": [np.nan, 2.0, 4.0, 7.0]})
    out, _ = run_op("rank", df, {"column": "v", "by": ["g"], "among": "t"})
    assert out["v_rank"].iloc[1] == out["v_rank"].iloc[2] == 1.0  # the only group with a value
    assert out["v_rank"].iloc[[0, 3]].isna().all()


def test_rank_works_on_nullable_and_empty_frames_and_keeps_names_unique():
    df = pd.DataFrame({"v": pd.array([3, None, 1], dtype="Int64"), "v_rank": [0, 0, 0]})
    out, _ = run_op("rank", df, {"column": "v"})
    assert list(out.columns) == ["v", "v_rank", "v_rank_2"]
    assert out["v_rank_2"].iloc[[0, 2]].tolist() == [1.0, 0.5]
    empty, _ = run_op(
        "rank", pd.DataFrame({"g": ["a"], "v": [1.0]}).iloc[:0], {"column": "v", "by": ["g"]}
    )
    assert len(empty) == 0 and "v_rank" in empty.columns


@pytest.mark.parametrize(
    "params, message",
    [
        ({"column": "nope"}, "unknown column 'nope'"),
        ({"column": "g"}, "not numeric"),
        ({"column": "v", "by": ["v"]}, "different columns"),
        ({"column": "v", "among": "v"}, "different columns"),
        ({"column": "v", "by": ["g"], "among": "g"}, "different columns"),
        ({"column": "v", "by": ["g", "g"]}, "twice"),
        ({"column": "v", "by": ["nope"]}, "unknown columns"),
        ({"column": "v", "among": "nope"}, "unknown column 'nope'"),
    ],
)
def test_rank_rejects_what_it_cannot_rank(params, message):
    with pytest.raises(ModuleError, match=message):
        run_op("rank", _RANK_ROWS, params)


def test_rank_respects_the_cell_cap(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 6)
    with pytest.raises(ModuleError, match="cells"):
        run_op("rank", pd.DataFrame({"a": [1.0, 2.0, 3.0], "b": [1, 2, 3]}), {"column": "a"})


def test_a_pivot_of_decimal_whole_numbers_joins_back_to_the_integer_key():
    games = pd.DataFrame({"season": [1, 1, 1], "team": [1104.0, 1105.0, 1104.0], "win": [1, 0, 0]})
    pivot = {"index": "season", "column": "team", "value": "win", "agg": "mean"}
    wide, _ = run_op("pivot", games, pivot)
    long, _ = run_op("unpivot", wide, {"keep": ["season"], "name": "team", "value": "win_pct"})
    ints = pd.DataFrame({"season": [1, 1], "team": [1104, 1105]})
    joined, _ = run_op("join", ints, {"other_dataset_id": 1, "keys": ["season", "team"]}, long)
    assert joined["win_pct"].tolist() == [0.5, 0.0]


def test_calc_builds_the_great_circle_distance_and_the_bearing_between_two_points():
    df = pd.DataFrame(
        {
            "lat1": [40.7, 40.78, 51.5],
            "lon1": [-74.0, -73.95, -0.12],
            "lat2": [40.75, 40.64, 48.85],
            "lon2": [-73.98, -73.78, 2.35],
        }
    )
    a = (
        "sin(radians((lat2 - lat1) / 2)) ** 2"
        " + cos(radians(lat1)) * cos(radians(lat2)) * sin(radians((lon2 - lon1) / 2)) ** 2"
    )
    lat1, lon1, lat2, lon2 = (np.radians(df[c]) for c in ("lat1", "lon1", "lat2", "lon2"))
    h = (
        np.sin((lat2 - lat1) / 2) ** 2
        + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    )
    expected = 2 * 6371 * np.arcsin(np.sqrt(h))
    np.testing.assert_allclose(calc(f"2 * 6371 * atan2(sqrt({a}), sqrt(1 - ({a})))", df), expected)
    bearing = np.arctan2(
        np.sin(lon2 - lon1) * np.cos(lat2),
        np.cos(lat1) * np.sin(lat2) - np.sin(lat1) * np.cos(lat2) * np.cos(lon2 - lon1),
    )
    y = "sin(radians(lon2 - lon1)) * cos(radians(lat2))"
    x = (
        "cos(radians(lat1)) * sin(radians(lat2))"
        " - sin(radians(lat1)) * cos(radians(lat2)) * cos(radians(lon2 - lon1))"
    )
    np.testing.assert_allclose(calc(f"atan2({y}, {x})", df), bearing)


def days_of(values):
    """The days since 1970-01-01 (a fraction for a time of day), as pandas counts them."""
    spans = (pd.to_datetime(values) - pd.Timestamp(0)) / pd.Timedelta(days=1)
    return np.asarray(spans, dtype=float)


def test_calc_days_counts_the_days_since_1970_of_dates_and_of_text_dates():
    stamps = ["2020-01-01 12:00", "2021-03-01 00:00", None, "1969-12-31 06:00"]
    df = pd.DataFrame(
        {
            "when": pd.to_datetime(stamps).as_unit("ms"),
            "text": stamps,
            "day": ["2020-01-01", "2020-01-02", "2020-01-03", None],
            "slash": ["2020/1/1", "2020/1/2", "2020/1/3", None],
            "eight": ["20200101", "20200102", "20200103", None],
            "a b": pd.to_datetime(stamps).as_unit("s"),
        }
    )
    expected = days_of(stamps)  # the time of day is a fraction; a missing date is empty
    np.testing.assert_allclose(calc("days(when)", df), expected)
    np.testing.assert_allclose(calc("days(text)", df), expected)
    np.testing.assert_allclose(calc('days(col("a b"))', df), expected)
    days = days_of(["2020-01-01", "2020-01-02", "2020-01-03", None])
    for name in ("day", "slash", "eight"):
        np.testing.assert_allclose(calc(f"days({name})", df), days)
    np.testing.assert_allclose(calc("days(text) - days(when)", df), [0, 0, np.nan, 0])
    assert calc("days(when) < 18262.75", df).tolist() == [1, 0, 0, 1]  # empty: false
    assert calc("isnull(days(day))", df).tolist() == [0, 0, 0, 1]


def test_calc_days_reads_a_date_far_from_1970_and_one_with_a_zone():
    far = pd.DataFrame({"d": pd.to_datetime(["1000-01-01", "3000-06-15"]).as_unit("s")})
    expected = (far["d"] - pd.Timestamp(0).as_unit("s")) / pd.Timedelta(days=1)
    np.testing.assert_allclose(calc("days(d)", far), expected.to_numpy())
    assert calc("days(d)", far)[0] == -354285  # 1000-01-01
    tokyo = pd.to_datetime(["2020-01-01 09:00", None]).tz_localize("Asia/Tokyo").as_unit("ms")
    # the wall time of the column's zone
    np.testing.assert_allclose(
        calc("days(d)", pd.DataFrame({"d": tokyo})), [float(days_of("2020-01-01 09:00")), np.nan]
    )


def test_calc_days_of_nothing_is_empty_and_of_an_empty_table_is_an_empty_column():
    dates = pd.DataFrame({"d": pd.to_datetime([None, None]).as_unit("ms")})
    assert np.isnan(calc("days(d)", dates)).all()
    none = pd.DataFrame({"d": pd.Series([None, None], dtype=object)})
    assert np.isnan(calc("days(d)", none)).all()
    for dtype in ("datetime64[ms]", "object"):
        empty = pd.DataFrame({"d": pd.Series([], dtype=dtype)})
        assert calc("days(d)", empty).shape == (0,)


def test_calc_days_reads_whole_numbers_that_training_reads_as_dates():
    hours = pd.date_range("2009-07-01", periods=40, freq="7h")
    stamps = [*hours.strftime("%Y-%m-%d %H:%M"), None]
    df = pd.DataFrame(
        {
            "hourly": pd.array([*hours.strftime("%Y%m%d%H").astype(int), None], dtype="Int64"),
            "unix": pd.array(
                [*((hours - pd.Timestamp(0)) // pd.Timedelta(seconds=1)), None], dtype="Int64"
            ),
            "text": stamps,
        }
    )
    expected = days_of(stamps)  # as for the same dates written as text; a missing one is empty
    np.testing.assert_allclose(calc("days(hourly)", df), expected)
    np.testing.assert_allclose(calc("days(unix)", df), expected)
    hours_ahead = calc("floor(days(hourly) * 24 + 0.5) + 3", df)[:2]
    assert (hours_ahead - np.floor(days_of(stamps[:2]) * 24 + 0.5)).tolist() == [3, 3]


def test_calc_number_reads_the_first_number_in_a_text():
    df = pd.DataFrame(
        {
            "seed": ["W01", "X16a", "Y11b", None, "Z08"],
            "other": ["X16b", "W01", "Z04", "Y02", None],
            "text": ["-3.5 kg", "1,200", "no digits", ".5 left", "v2.0.1"],
            "n": [1.5, np.nan, 3.0, 4.0, 5.0],
            "a b": ["#7", "8th", "+9", "x", ""],
            "d": pd.to_datetime(["2020-01-01"] * 5),
        }
    )
    np.testing.assert_allclose(calc("number(seed)", df), [1, 16, 11, np.nan, 8])
    # the sign and the decimal point belong to the number, a comma ends it (no thousands)
    np.testing.assert_allclose(calc("number(text)", df), [-3.5, 1, np.nan, 0.5, 2.0])
    np.testing.assert_allclose(calc("number(n)", df), [1.5, np.nan, 3, 4, 5])  # as it is
    np.testing.assert_allclose(calc('number(col("a b"))', df), [7, 8, 9, np.nan, np.nan])
    np.testing.assert_allclose(
        calc("number(seed) - number(other)", df), [-15, 15, 7, np.nan, np.nan]
    )
    with pytest.raises(ModuleError, match="column 'd' holds"):
        calc("number(d)", df)
    for text, message in (
        ("number(1)", "takes a column name"),
        ('number("seed")', "takes a column name"),
        ("number()", "takes 1 argument"),
        ("number(seed, other)", "takes 1 argument"),
        ("number(nope)", "unknown column 'nope'"),
    ):
        with pytest.raises(ModuleError, match=message):
            calc(text, df)


def test_calc_days_refuses_what_is_not_a_date_and_leaves_numbers_as_they_are():
    df = pd.DataFrame(
        {
            "n": [1.0, 2.0],
            "i": [1, 2],
            "count": [20090701, 2],  # a number of 8 digits, but not every value a date
            "flag": [True, False],
            "first": ["7/1/2015", "7/2/2015"],
            "word": ["a", "b"],
            "mixed": ["2020-01-01", "2020-01-02 10:00"],
            "d": pd.to_datetime(["2020-01-01", "2020-01-02"]),
        }
    )
    for name in ("n", "i", "count", "flag"):  # a number is not a date, even as nanoseconds
        with pytest.raises(ModuleError, match=f"column '{name}' holds numbers, not dates"):
            calc(f"days({name})", df)
    with pytest.raises(ModuleError, match="column 'first' has text that is not a date written"):
        calc("days(first)", df)
    with pytest.raises(ModuleError, match="column 'word' has text that is not a date written"):
        calc("days(word)", df)
    with pytest.raises(ModuleError, match="column 'mixed' has dates that cannot be read"):
        calc("days(mixed)", df)
    # a date is still not a number in the rest of the language
    with pytest.raises(ModuleError, match="column 'd' is not numeric"):
        calc("d + 1", df)
    np.testing.assert_allclose(calc("n + i", df), [2.0, 4.0])
    for text, message in (
        ("days(n + 1)", "takes a column name"),
        ("days(1)", "takes a column name"),
        ('days("d")', "takes a column name"),
        ("days()", "takes 1 argument"),
        ("days(d, d)", "takes 1 argument"),
        ("days(nope)", "unknown column 'nope'"),
        ('days(col("nope"))', "unknown column 'nope'"),
        ("days(d=d)", "takes no named arguments"),
    ):
        with pytest.raises(ModuleError, match=message):
            calc(text, df)


def _sliced(df, conditions):
    module = get_builtin("rslice")
    params = validate_args(module.params, {"row_conditions": conditions})
    out = module.run(df, params, ModuleContext(None, None))
    return out.df, out.notes


def test_row_conditions_take_a_value_in_quotes_as_written():
    df = pd.DataFrame(
        {"country": ["Trinidad & Tobago", "Peru", "Cote d'Ivoire", "A | B"], "n": [1, 2, 3, 4]}
    )
    kept, notes = _sliced(df, 'country == "Trinidad & Tobago"')
    assert kept["n"].tolist() == [1] and notes == ()
    assert _sliced(df, "country != 'Peru' & n < 4")[0]["n"].tolist() == [1, 3]
    assert _sliced(df, 'country == "A | B" | n == 2')[0]["n"].tolist() == [2, 4]
    assert _sliced(df, "country == Cote d'Ivoire")[0]["n"].tolist() == [3]  # unquoted as before
    assert _sliced(df, 'n == "2"')[0]["n"].tolist() == [2]  # a quoted number fits a number column
    with pytest.raises(ModuleError, match="not closed"):
        _sliced(df, 'country == "Peru')
    with pytest.raises(ModuleError, match="not closed.*other quotes"):
        _sliced(df, "country == '76ers")  # an unquoted value that begins with a quote
    teams = pd.DataFrame({"team": ["'76ers", "Nets"]})
    assert _sliced(teams, 'team == "\'76ers"')[0]["team"].tolist() == ["'76ers"]
    with pytest.raises(ModuleError, match="NUL"):
        _sliced(df, "country == \x000\x00")
    with pytest.raises(ModuleError, match="after the closing quote"):
        _sliced(df, 'country == "Peru"x')


def test_row_conditions_note_a_text_value_that_no_row_holds():
    df = pd.DataFrame({"label": ["A", "B", "C"], "n": [1, 2, 3]})
    kept, notes = _sliced(df, "label != b & label != Z | n > 5 & label != b")
    assert kept["label"].tolist() == ["A", "B", "C"]
    assert [(n["kind"], n["column"], n["value"]) for n in notes] == [
        ("condition_value_absent", "label", "b"),
        ("condition_value_absent", "label", "Z"),
    ]  # b, twice in the conditions, is noted once
    assert "'label != b' holds for every row" in notes[0]["message"]
    assert _sliced(df, 'label != "B"')[1] == ()  # quoted: B is there
    module = get_builtin("replace")
    params = validate_args(
        module.params, {"column": "n", "value": "0", "row_conditions": "label == D"}
    )
    out = module.run(df, params, ModuleContext(None, None))
    assert out.df["n"].tolist() == [1, 2, 3]
    assert "'label == D' matches no row" in out.notes[0]["message"]


def test_rslice_compares_a_date_column_with_a_date_written_year_month_day():
    stamps = ["2020-01-01 08:30", "2020-01-02 00:00", None, "2020-01-03 23:59"]
    df = pd.DataFrame({"id": [1, 2, 3, 4], "d": pd.to_datetime(stamps).as_unit("ms")})

    def ids(conditions):
        out, _ = run_op("rslice", df, {"row_conditions": conditions})
        return out["id"].tolist()

    assert ids("d < 2020-01-02") == [1]
    assert ids("d <= 2020-01-02") == [1, 2]  # a date without a time is midnight
    assert ids("d >= 2020-01-02") == [2, 4]  # an empty date matches nothing
    assert ids("d > 2020/1/2") == [4]
    assert ids("d == 2020-01-02") == [2]
    assert ids("d != 2020-01-02") == [1, 3, 4]  # as for numbers, an empty value differs
    assert ids("d == 2020-01-01 08:30") == [1]
    assert ids("d < 2020-01-01 08:30:01 & d > 2020-01-01T08:00") == [1]
    assert ids("d >= 20200102 & d < 20200103") == [2]
    assert ids("d is empty") == [3]
    assert ids("d is not empty & id > 1") == [2, 4]
    assert ids("d < 1900-01-01 | d >= 2020-01-03") == [4]
    assert ids("d >= 2020-01-01 & d < 2020-01-01") == []
    for text in ("yesterday", "2020-13-45", "01/02/2020", "2020-01", "3", "2020-01-01Z"):
        with pytest.raises(ModuleError, match="does not fit column 'd'; write a date as"):
            run_op("rslice", df, {"row_conditions": f"d < {text}"})
    far, _ = run_op("rslice", df, {"row_conditions": "d > 9999-01-01"})
    assert far.empty
    none = pd.DataFrame({"d": pd.to_datetime([None, None]).as_unit("ms")})
    out, _ = run_op("rslice", none, {"row_conditions": "d > 2020-01-01"})
    assert out.empty
    out, _ = run_op("rslice", df.iloc[:0], {"row_conditions": "d > 2020-01-01"})
    assert out.empty


def test_rslice_reads_a_date_in_the_zone_of_the_column():
    stamps = pd.to_datetime(["2020-01-01 09:00", "2020-01-02 09:00"]).tz_localize("Asia/Tokyo")
    df = pd.DataFrame({"id": [1, 2], "d": stamps.as_unit("ms")})

    def ids(conditions):
        out, _ = run_op("rslice", df, {"row_conditions": conditions})
        return out["id"].tolist()

    assert ids("d >= 2020-01-02") == [2]
    assert ids("d == 2020-01-01 09:00") == [1]  # the wall time of the column's zone
    # a zone that is given is converted: 09:00 in Tokyo is 00:00 UTC
    assert ids("d < 2020-01-01T00:00:00+00:00") == []
    assert ids("d <= 2020-01-01T00:00:00+00:00") == [1]
    naive = pd.DataFrame({"d": pd.to_datetime(["2020-01-01"])})
    with pytest.raises(ModuleError, match="does not fit column 'd'"):
        run_op("rslice", naive, {"row_conditions": "d < 2020-01-01T00:00:00+00:00"})


def test_rslice_and_replace_take_a_date_column_of_a_csv_as_dates():
    """A CSV column of dates without a time is stored as dates (date32), and a module reads it
    as datetime.date objects, not datetime64: its conditions compare dates, and replace writes
    a date."""
    days = [datetime.date(2020, 1, 1), datetime.date(2020, 1, 2), None, datetime.date(2020, 1, 3)]
    table = pa.table({"id": [1, 2, 3, 4], "d": pa.array(days, pa.date32())})
    df = table.to_pandas(types_mapper=ingest._NULLABLE.get)  # as the module handler reads it
    assert df["d"].dtype == object

    def ids(conditions):
        out, _ = run_op("rslice", df, {"row_conditions": conditions})
        return out["id"].tolist()

    assert ids("d < 2020-01-02") == [1]
    assert ids("d <= 2020-01-02") == [1, 2]
    assert ids("d >= 2020-01-02") == [2, 4]  # an empty date matches nothing
    assert ids("d == 2020-01-02") == [2]
    assert ids("d != 2020-01-02") == [1, 3, 4]
    assert ids("d < 2020-01-02 08:30") == [1, 2]  # a date is midnight
    assert ids("d is empty") == [3]
    with pytest.raises(ModuleError, match="does not fit column 'd'; write a date as"):
        ids("d < yesterday")
    out, _ = run_op(
        "replace", df, {"column": "d", "value": "2021-05-06", "row_conditions": "d is empty"}
    )
    assert out["d"].tolist() == [*days[:2], datetime.date(2021, 5, 6), days[3]]
    assert pa.Table.from_pandas(out).schema.field("d").type == pa.date32()
    with pytest.raises(ModuleError, match="holds dates without a time of day"):
        run_op("replace", df, {"column": "d", "value": "2021-05-06 08:30"})
    far = pa.table(
        {"d": pa.array([datetime.date(1, 1, 1), datetime.date(9999, 12, 31)], pa.date32())}
    )
    far = far.to_pandas(types_mapper=ingest._NULLABLE.get)
    out, _ = run_op("rslice", far, {"row_conditions": "d > 2020-01-01"})
    assert out["d"].tolist() == [datetime.date(9999, 12, 31)]


def test_rslice_and_replace_on_other_columns_are_as_they_were():
    df = pd.DataFrame(
        {
            "n": [1, 2, 3],
            "x": [1.5, 2.5, np.nan],
            "s": ["2020-01-01", "b", "c"],
            "f": [True, False, True],
        }
    )
    assert run_op("rslice", df, {"row_conditions": "n >= 2"})[0]["n"].tolist() == [2, 3]
    assert run_op("rslice", df, {"row_conditions": "s < b"})[0]["n"].tolist() == [1]  # text is text
    assert run_op("rslice", df, {"row_conditions": "f == true"})[0]["n"].tolist() == [1, 3]
    for text in ("n < 2020-01-01", "x < 2020-01-01", "f == 2020-01-01"):
        with pytest.raises(ModuleError, match="does not fit column"):
            run_op("rslice", df, {"row_conditions": text})
    stamps = pd.DataFrame({"d": pd.to_datetime(["2020-01-01", "2020-02-01"])})
    out, _ = run_op(
        "replace",
        stamps,
        {"column": "d", "value": "2021-05-06", "row_conditions": "d > 2020-01-15"},
    )
    assert out["d"].tolist() == [pd.Timestamp("2020-01-01"), pd.Timestamp("2021-05-06")]


def test_dates_build_a_customer_table_with_a_history_and_a_label_as_pandas_does():
    rng = np.random.default_rng(7)
    n = 400
    minutes = pd.to_timedelta(rng.integers(0, 330 * 24 * 60, n), unit="min")
    lines = pd.DataFrame(
        {
            "customer": rng.integers(1, 61, n),
            "ordered": (pd.Timestamp("2011-01-01") + minutes).as_unit("ms"),
            "amount": rng.gamma(2.0, 20.0, n).round(2),
        }
    )
    lines.loc[rng.choice(n, 15, replace=False), "ordered"] = pd.NaT  # no date: in neither part
    customers = pd.DataFrame({"customer": np.arange(1, 71)})  # some never bought
    cut, end = "2011-07-01", "2011-10-01"
    stamps = lines["ordered"]

    with_days, _ = run_op("calc", lines, {"name": "day", "expression": "days(ordered)"})
    history, _ = run_op("rslice", with_days, {"row_conditions": f"ordered < {cut}"})
    in_window = f"ordered >= {cut} & ordered < {end}"
    window, _ = run_op("rslice", with_days, {"row_conditions": in_window})
    # the same rows by pandas
    assert len(history) == int((stamps < pd.Timestamp(cut)).sum())
    assert len(window) == int(((stamps >= pd.Timestamp(cut)) & (stamps < pd.Timestamp(end))).sum())
    assert len(history) + len(window) < n  # the empty dates and the later days are in neither

    join = {"other_dataset_id": 1, "key": "customer", "summarize": True, "stats": "last,max,sum"}
    summary, _ = run_op("join", customers, {**join, "columns": ["day", "amount"]}, history)
    cut_day = float(days_of(cut))
    summary, _ = run_op("calc", summary, {"name": "recency", "expression": f"{cut_day} - day_max"})
    bought, _ = run_op("join", customers, {**join, "columns": ["amount"]}, window)
    summary["label"] = (bought["rows"].fillna(0) > 0).astype(int)

    old = lines[stamps < pd.Timestamp(cut)]
    by = (
        old.groupby("customer")
        .agg(rows=("amount", "size"), amount_sum=("amount", "sum"), last=("ordered", "max"))
        .reindex(customers["customer"])
    )
    assert summary["rows"].fillna(0).tolist() == by["rows"].fillna(0).tolist()
    np.testing.assert_allclose(
        summary["amount_sum"].to_numpy(float), by["amount_sum"].to_numpy(float)
    )
    since = (pd.Timestamp(cut) - by["last"]).dt.total_seconds().to_numpy() / 86400
    np.testing.assert_allclose(summary["recency"].to_numpy(float), since)
    assert summary["recency"].min() > 0  # the last purchase of the history is before the cut
    later = lines[(stamps >= pd.Timestamp(cut)) & (stamps < pd.Timestamp(end))]
    expected = customers["customer"].isin(later["customer"]).astype(int)
    assert summary["label"].tolist() == expected.tolist()
    assert 0 < summary["label"].sum() < len(summary)  # both labels are there


def test_a_date_that_the_clock_skips_or_shows_twice_is_refused_in_the_zone_of_the_column():
    stamps = pd.to_datetime(["2020-03-08 12:00", "2020-11-01 12:00"]).tz_localize(
        "America/New_York"
    )
    df = pd.DataFrame({"d": stamps.as_unit("ms")})
    for text in ("2020-03-08 02:30", "2020-11-01 01:30"):  # skipped; shown twice
        with pytest.raises(ModuleError, match="does not exist or is ambiguous in the time zone"):
            run_op("rslice", df, {"row_conditions": f"d < {text}"})
        with pytest.raises(ModuleError, match="does not exist or is ambiguous in the time zone"):
            run_op("replace", df, {"column": "d", "value": text})
    out, _ = run_op("rslice", df, {"row_conditions": "d < 2020-03-08 03:30"})  # a time that exists
    assert out.empty
    out, _ = run_op("rslice", df, {"row_conditions": "d >= 2020-11-01 00:30"})
    assert len(out) == 1


def test_replace_refuses_a_date_that_the_column_cannot_hold():
    df = pd.DataFrame({"d": pd.to_datetime(["2020-01-01", "2020-02-01"]).astype("datetime64[ns]")})
    for conditions in ("", "d > 2020-01-15", "d > 2030-01-01"):  # also when no row is changed
        with pytest.raises(ModuleError, match="out of the range of the dates of 'd'"):
            run_op(
                "replace",
                df,
                {"column": "d", "value": "9999-01-01", "row_conditions": conditions},
            )
    wide = df.astype({"d": "datetime64[ms]"})
    out, _ = run_op("replace", wide, {"column": "d", "value": "9999-01-01"})
    assert (out["d"] == pd.Timestamp("9999-01-01")).all()


def test_calc_reads_a_date_column_once_however_often_it_is_used(monkeypatch):
    df = pd.DataFrame({"d": ["2020-01-01", "2020-01-05"], "e": ["2020-01-02", "2020-01-03"]})
    calls = []
    real = registry.read_dates

    def counting(values, label, *args, **kwargs):
        calls.append(label)
        return real(values, label, *args, **kwargs)

    monkeypatch.setattr(registry, "read_dates", counting)
    values = calc("days(d) - days(e) + days(d) * 0 + days(col('d')) + days(e)", df)
    np.testing.assert_allclose(values, 2 * days_of(df["d"]))  # d - e + 0 + d + e
    assert sorted(calls) == ["column 'd'", "column 'e'"]


def test_the_order_column_keeps_its_message_for_dates_in_mixed_formats():
    df = pd.DataFrame({"t": ["2020-01-01", "2020-01-02 10:00"], "g": ["a", "a"], "v": [1.0, 2.0]})
    with pytest.raises(ModuleError) as raised:
        run_op("rolling", df, {"order": "t", "by": ["g"], "columns": ["v"]})
    assert str(raised.value) == "order column 't' has dates that cannot be read in one format"


def _group_with_notes(df, params):
    module = get_builtin("group")
    out = module.run(df.copy(), validate_args(module.params, params), ModuleContext(None, None))
    return validate_output(out.df), out.notes


def test_group_summarizes_the_rows_of_each_key_like_a_summarizing_join():
    readings = pd.DataFrame(
        {
            "id": [1, 1, 1, 2, 2, None],
            "ref": [10.0, 20.0, np.nan, 5.0, 7.0, 1.0],
            "kind": ["a", "b", "a", "a", None, "b"],
            "rain": [3.0, 3.0, 3.0, 0.5, 0.5, 9.0],
        }
    )
    out, notes = _group_with_notes(readings, {"key": "id", "keep": ["rain"]})
    # the kept column first under its own name, then the summary (no counts by default)
    assert list(out.columns) == [
        "id",
        "rain",
        "rows",
        *[f"ref_{how}" for how in ("mean", "min", "max", "sum")],
        "kind_nunique",
    ]
    assert list(out["id"]) == [1, 2] and list(out["rain"]) == [3.0, 0.5]
    assert list(out["rows"]) == [3, 2] and list(out["ref_mean"]) == [15.0, 6.0]
    assert [n["kind"] for n in notes] == ["group_empty_key"] and notes[0]["rows"] == 1
    # the rows to predict, without the column kept: the same columns but that one
    out_test, _ = _group_with_notes(readings.drop(columns=["rain"]), {"key": "id"})
    assert list(out_test.columns) == [c for c in out.columns if c != "rain"]
    # counts when named; a kept column that varies within a key keeps its first value, noted
    out, notes = _group_with_notes(
        readings.dropna(subset=["id"]), {"key": "id", "keep": ["ref"], "stats": "counts"}
    )
    assert list(out.columns) == ["id", "ref", "rows", "kind_nunique", "kind_a", "kind_b"]
    assert list(out["ref"]) == [10.0, 5.0] and list(out["kind_a"]) == [2, 1]
    assert [n["kind"] for n in notes] == ["group_keep_varies"] and notes[0]["columns"] == ["ref"]
    # a kept column named like a summary column keeps its value under a name of its own
    out, _ = _group_with_notes(
        readings.rename(columns={"rain": "rows"}), {"key": "id", "keep": ["rows"]}
    )
    assert list(out.columns[:4]) == ["id", "rows", "rows_2", "ref_mean"]
    assert list(out["rows"]) == [3.0, 0.5] and list(out["rows_2"]) == [3, 2]
    # several key columns, the statistics named, only the columns named
    out, _ = _group_with_notes(
        readings.assign(day=[1, 1, 2, 1, 1, 1]),
        {"keys": ["id", "day"], "stats": "max", "columns": ["ref"]},
    )
    assert list(out.columns) == ["id", "day", "rows", "ref_max"]
    assert out[["id", "day", "rows"]].values.tolist() == [[1, 1, 2], [1, 2, 1], [2, 1, 2]]
    assert list(out["ref_max"].fillna(-1)) == [20.0, -1, 7.0]
    for params, message in (
        ({}, "name the key column"),
        ({"key": "id", "keys": ["id"]}, "not both"),
        ({"key": "id", "columns": ["zz"]}, "unknown columns"),
        ({"key": "id", "keep": ["zz"]}, "unknown columns"),
        ({"key": "zz"}, "unknown column"),
    ):
        with pytest.raises(ModuleError, match=message):
            _group_with_notes(readings, params)


def test_group_leaves_the_counts_out_with_a_note_when_they_would_pass_the_cell_cap(monkeypatch):
    readings = pd.DataFrame({"id": [1, 1, 2], "kind": ["a", "b", "c"], "v": [1.0, 2.0, 3.0]})
    # 2 keys x (id + rows + 4 v stats + kind_nunique) = 14 cells fit, + 3 counts = 20 do not
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 16)
    out, notes = _group_with_notes(readings, {"key": "id", "stats": "mean,min,max,sum,counts"})
    assert "kind_a" not in out.columns and "kind_nunique" in out.columns
    assert [n["kind"] for n in notes] == ["join_counts_left_out"]


# --- join: only the rows of the other dataset from before the row's time -------------------


def _visits() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Customers asked about on a date, and their purchases (not in order of date)."""
    base = pd.DataFrame(
        {"id": [1, 1, 2, 3], "asked": ["2026-03-10", "2026-03-01", "2026-03-10", "2026-03-10"]}
    )
    other = pd.DataFrame(
        {
            "id": [1, 1, 1, 2],
            "bought": ["2026-03-05", "2026-02-01", "2026-03-10", "2026-03-11"],
            "amount": [20, 10, 40, 80],
        }
    )
    return base, other


def _join_before(base, other, **params):
    params = {
        "other_dataset_id": 1,
        "key": "id",
        "summarize": True,
        "time": "asked",
        "other_time": "bought",
        **params,
    }
    module = get_builtin("join")
    out = module.run(base.copy(), validate_args(module.params, params), ModuleContext(other, None))
    return validate_output(out.df), list(out.notes)


def test_join_with_a_time_summarizes_only_the_rows_from_before_it():
    base, other = _visits()
    out, notes = _join_before(base, other, stats="sum,last")
    assert list(out.columns) == ["id", "asked", "rows", "amount_sum", "amount_last"]
    # a row of the same day is not before; rows with no earlier row get empty values
    assert list(out["rows"].fillna(-1)) == [2, 1, -1, -1]
    assert list(out["amount_sum"].fillna(-1)) == [30, 10, -1, -1]
    assert list(out["amount_last"].fillna(-1)) == [20, 10, -1, -1]  # the latest by time
    by_kind = {n["kind"]: n for n in notes}
    assert by_kind["join_no_earlier"]["rows"] == 1  # customer 2 bought only later
    assert "1 of 4 rows" in by_kind["join_unmatched"]["message"]  # customer 3 is not there


def test_join_with_a_span_leaves_out_rows_further_back():
    base, other = _visits()
    out, _ = _join_before(base, other, stats="sum", span=10)
    assert list(out["amount_sum"].fillna(-1)) == [20, -1, -1, -1]
    out, _ = _join_before(base, other, stats="sum", span=28)  # 2026-02-01 to 03-01
    assert list(out["amount_sum"].fillna(-1)) == [20, 10, -1, -1]


def test_join_with_a_time_reads_numbers_and_leaves_rows_without_one_empty():
    base = pd.DataFrame({"id": [1, 1], "asked": [5.0, None]})
    other = pd.DataFrame({"id": [1, 1], "bought": [4.0, None], "amount": [3, 9]})
    out, _ = _join_before(base, other, stats="sum")
    assert list(out["amount_sum"].fillna(-1)) == [3, -1]


def test_join_with_a_time_makes_the_same_columns_whatever_the_rows_asked_about():
    base, other = _visits()
    other = other.assign(kind=["web", "shop", "web", "shop"])
    early = pd.DataFrame({"id": [1], "asked": ["2026-01-01"]})  # nothing is earlier
    columns = [list(_join_before(rows, other)[0].columns) for rows in (base, early)]
    assert columns[0] == columns[1]
    assert {"kind_web", "kind_shop"} <= set(columns[0])
    assert _join_before(early, other)[0]["rows"].isna().all()


def test_join_with_a_time_keeps_it_when_only_some_columns_are_added():
    base, other = _visits()
    out, _ = _join_before(base, other, stats="sum", columns=["amount"])
    assert list(out.columns) == ["id", "asked", "rows", "amount_sum"]


@pytest.mark.parametrize(
    "params, message",
    [
        ({"summarize": False}, "summarize"),
        ({"other_time": ""}, "other_time"),
        ({"time": ""}, "time"),
        ({"time": "", "other_time": "", "span": 3}, "time"),
        ({"other_time": "amount"}, "both"),
    ],
)
def test_join_with_a_time_refuses_what_it_cannot_do(params, message):
    base, other = _visits()
    with pytest.raises(ModuleError, match=message):
        _join_before(base, other, **params)


def test_join_with_a_time_refuses_too_many_earlier_rows(monkeypatch):
    base, other = _visits()
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 4)
    with pytest.raises(ModuleError, match="span"):
        _join_before(base, other)


def test_a_long_run_of_blanks_after_a_date_is_refused_quickly():
    text = "2015-01-01 " + " " * 100_000 + "\nx"
    started = time.perf_counter()
    with pytest.raises(registry.ModuleError, match="not a date"):
        registry.read_dates(pd.Series([text]), "column 'd'")
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(
    "text",
    ["2015-07-01", "  2015/7/1  ", "2015-07-01T10:00:00", "2015-07-01 10:00  ", "20150701 "],
)
def test_text_read_as_a_date(text):
    assert registry.DATE_TEXT.fullmatch(text)


@pytest.mark.parametrize("text", ["2015-07", "01/07/2015", "2015-07-01x", "2015-07-01 \nx"])
def test_text_not_read_as_a_date(text):
    assert not registry.DATE_TEXT.fullmatch(text)


def test_kmeans_assigns_a_few_rows_at_a_time(monkeypatch):
    df = blobs()
    _, state = run_op("kmeans_train", df, {"columns": ["a", "b"], "k": 3, "seed": 1})
    whole, _ = run_op("kmeans_predict", df, {"module_model_id": 1}, state=state)
    monkeypatch.setattr(unsupervised, "NEAREST_CELLS", 7)  # two rows at a time for 3 clusters
    parts, _ = run_op("kmeans_predict", df, {"module_model_id": 1}, state=state)
    assert list(parts["cluster"]) == list(whole["cluster"])
    assert sorted(np.bincount(parts["cluster"])) == [20, 20, 20]
