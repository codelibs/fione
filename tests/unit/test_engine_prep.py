import json
import pickle
import warnings

import joblib
import numpy as np
import pandas as pd
import pytest

from fione.data import frames
from fione.engine.config import ConfigError, Deadline, DeadlineExceeded, TargetError
from fione.engine.families import LinearWide
from fione.engine.features import CodeLevels
from fione.engine.prep import (
    LINEAR_LEVELS,
    Prep,
    infer_task,
    integer_date_format,
    is_notation,
    is_prose,
    number_list_shape,
    validate_target,
)

RNG = np.random.default_rng(0)


def _frame(n=6000):
    return pd.DataFrame(
        {
            "num": RNG.normal(size=n),
            "empty": np.full(n, np.nan),
            "const": np.ones(n),
            "ids": [f"user-{i}" for i in range(5000)] + [f"user-{i}" for i in range(n - 5000)],
            "pref": RNG.choice(["東京", "大阪", "名古屋"], size=n),
            "flag": RNG.choice([True, False], size=n),
            "when": pd.date_range("2024-01-01", periods=n, freq="h"),
        }
    )


# --- Prep.fit ---------------------------------------------------------------


def test_fit_drops_all_null_and_constant_columns():
    prep = Prep().fit(_frame())
    assert prep.dropped == ["empty", "const"]


def test_fit_stops_when_its_deadline_has_expired():
    with pytest.raises(DeadlineExceeded):
        Prep().fit(_frame(), deadline=Deadline(0))
    assert Prep().fit(_frame(), deadline=Deadline(60)).columns == Prep().fit(_frame()).columns


def test_fit_frequency_encodes_high_cardinality_strings():
    prep = Prep().fit(_frame())
    tree = prep.tree(_frame())
    ids = tree.iloc[:, prep.feature_names.index("ids")]
    assert pd.api.types.is_float_dtype(ids)
    assert ids.iloc[0] == pytest.approx(2 / 6000)  # user-0 occurs twice
    assert ids.iloc[2000] == pytest.approx(1 / 6000)


def test_fit_keeps_japanese_categories_and_bool_as_category():
    prep = Prep().fit(_frame())
    tree = prep.tree(_frame())
    pref = tree.iloc[:, prep.feature_names.index("pref")]
    assert isinstance(pref.dtype, pd.CategoricalDtype)
    assert set(pref.cat.categories) == {"東京", "大阪", "名古屋"}
    flag = tree.iloc[:, prep.feature_names.index("flag")]
    assert set(flag.cat.categories) == {"True", "False"}


def test_fit_expands_datetime_columns():
    prep = Prep().fit(_frame())
    parts = [f"when__{p}" for p in ("year", "month", "day", "dayofweek", "ordinal")]
    assert all(p in prep.feature_names for p in parts)
    dense = prep.dense(_frame().head(2))
    row = dense.iloc[1, [prep.feature_names.index(p) for p in parts]].tolist()
    assert row == [2024, 1, 1, 0, pd.Timestamp("2024-01-01 01:00").timestamp()]


def test_feature_names_follow_column_order():
    prep = Prep().fit(_frame())
    assert prep.feature_names[:3] == ["num", "ids", "pref"]
    assert prep.feature_names[-2:] == ["when__ordinal", "when__hour"]  # it carries a time


# --- views ------------------------------------------------------------------


def test_views_use_safe_positional_column_names():
    df = pd.DataFrame({"price [USD]": [1.0, 2.0, 3.0], "a,b": ["x", "y", "x"]})
    prep = Prep().fit(df)
    for view in (prep.tree(df), prep.catboost(df), prep.dense(df)):
        assert list(view.columns) == ["f0", "f1"]
    assert prep.feature_names == ["price [USD]", "a,b"]


def test_catboost_view_uses_object_strings_with_na_marker():
    df = pd.DataFrame({"c": ["a", None, "b"], "n": [1.0, 2.0, 3.0]})
    view = Prep().fit(df).catboost(df)
    assert view["f0"].dtype == object
    assert view["f0"].tolist() == ["a", "__na__", "b"]


def test_catboost_view_reads_a_frequency_column_as_strings_unless_it_is_nearly_an_id():
    n = 1000
    df = pd.DataFrame(
        {
            "device": [f"d{i % 400}" for i in range(n)],
            "row_id": [f"r{i}" for i in range(n)],
            "near_id": [f"u{i % 950}" for i in range(n)],
            "n": np.arange(n, dtype=float),
        }
    )
    prep = Prep().fit(df)
    assert (
        prep.kind_of("device") == prep.kind_of("row_id") == prep.kind_of("near_id") == "frequency"
    )
    view = prep.catboost(df.assign(device=[None] + ["new"] + df["device"][2:].tolist()))
    assert view["f0"].dtype == object
    assert view["f0"].tolist()[:3] == ["__na__", "new", "d2"]
    assert view["f1"].dtype == view["f2"].dtype == float  # (almost) every value is its own
    assert prep.tree(df)["f0"].dtype == float  # the other views keep the frequency
    assert prep.catboost(df).index.equals(df.index)


def test_dense_view_codes_categories_and_imputes_medians():
    df = pd.DataFrame({"c": ["a", None, "b", "a"], "n": [1.0, np.nan, 3.0, 5.0]})
    view = Prep().fit(df).dense(df)
    assert view["f0"].tolist() == [0.0, -1.0, 1.0, 0.0]
    assert view["f1"].tolist() == [1.0, 3.0, 3.0, 5.0]


def test_linear_view_standardises_numbers_and_one_hot_encodes_the_rest():
    df = pd.DataFrame(
        {
            "num": [1.0, 2.0, 3.0, 4.0, np.nan, 100.0],
            "pref": ["東京", "大阪", "東京", "東京", "大阪", "名古屋"],
        }
    )
    prep = Prep().fit(df)
    view = prep.linear(df)
    assert list(view.columns) == ["f0", "f0_na", "f1_0", "f1_1", "f1_2"]  # f1: 東京 > 大阪 > 名古屋
    assert (view.dtypes == np.float64).all()
    assert view["f0"].abs().max() <= 5.0  # clipped
    assert view["f0_na"].tolist() == [0, 0, 0, 0, 1, 0]
    assert view[["f1_0", "f1_1", "f1_2"]].to_numpy().tolist()[:3] == [
        [1, 0, 0],
        [0, 1, 0],
        [1, 0, 0],
    ]
    odd = prep.linear(pd.DataFrame({"num": [np.inf], "pref": ["京都"]}))  # unseen level
    assert odd[["f1_0", "f1_1", "f1_2"]].to_numpy().sum() == 0


def test_linear_width_counts_the_view_columns():
    df = _frame()
    prep = Prep().fit(df)
    assert prep.linear_width == prep.linear(df).shape[1]


def test_linear_view_keeps_the_most_frequent_levels_only():
    levels = [f"c{i}" for i in range(40)]
    df = pd.DataFrame({"cat": [level for i, level in enumerate(levels) for _ in range(40 - i)]})
    view = Prep().fit(df).linear(df)
    assert view.shape[1] == LINEAR_LEVELS
    assert view.iloc[:, 0].sum() == 40  # c0 is the most frequent


def test_transform_tolerates_unseen_categories_and_extra_columns():
    prep = Prep().fit(_frame())
    new = (
        _frame(6000)
        .head(3)
        .assign(pref=["札幌", None, "東京"], ids=["new", None, "user-1"], extra=1)
    )
    tree = prep.tree(new)
    pref = tree.iloc[:, prep.feature_names.index("pref")]
    assert pref.isna().tolist() == [True, True, False]
    ids = tree.iloc[:, prep.feature_names.index("ids")].tolist()
    assert ids[0] == pytest.approx(1 / 6000) and np.isnan(ids[1]) and ids[2] > 0
    assert prep.catboost(new).iloc[0, prep.feature_names.index("pref")] == "札幌"
    assert prep.dense(new).shape == (3, len(prep.feature_names))


def test_transform_ignores_missing_dropped_columns():
    prep = Prep().fit(_frame())
    assert prep.tree(_frame().drop(columns=["empty", "const"])).shape[1] == len(prep.feature_names)


def test_transform_lists_all_missing_required_columns():
    prep = Prep().fit(_frame())
    with pytest.raises(ConfigError, match=r"missing columns: \['num', 'pref'\]"):
        prep.tree(_frame().drop(columns=["num", "pref"]))


def test_transform_coerces_numeric_and_datetime_strings():
    df = pd.DataFrame(
        {"n": [1.0, 2.0, np.inf], "d": pd.to_datetime(["2024-01-01", "2024-02-01", None])}
    )
    prep = Prep().fit(df)
    new = pd.DataFrame({"n": ["4", "bad", "6"], "d": ["2024-03-05", "2024年3月5日", "x"]})
    dense = prep.dense(new)
    assert dense["f0"].tolist() == [4.0, 1.5, 6.0]  # median of the finite fitted values
    assert prep.tree(new)["f2"].tolist()[:2] == [3, 3]  # month
    assert prep.tree(df)["f0"].isna().tolist() == [False, False, True]  # inf becomes NaN


def _stamps(n=300):
    return pd.Series(
        pd.date_range(pd.Timestamp("2012-10-02 09:00"), periods=n, freq="7h")
    ).dt.strftime("%d-%m-%Y %H:%M")


def test_date_strings_become_date_parts_and_read_day_first():
    df = pd.DataFrame({"n": RNG.normal(size=300), "stamp": _stamps()})
    prep = Prep().fit(df)
    assert prep.kind_of("stamp") == "datetime" and prep.dayfirst == ("stamp",)
    # one row of a later batch: the day-first reading is the one found when fitting
    one = prep.tree(pd.DataFrame({"n": [0.0], "stamp": ["03-11-2012 10:00"]}))
    assert one["f2"].tolist() == [11] and one["f3"].tolist() == [3]  # month, day


def _two_digit_dates():
    rng = np.random.default_rng(0)
    old = pd.Timestamp("1940-01-01") + pd.to_timedelta(rng.integers(0, 20000, 200), unit="D")
    return pd.DataFrame({"when": ["4/7/28", "2/20/15", *old.strftime("%m/%d/%y")[2:]]})


def test_two_digit_years_are_read_as_of_the_day_the_model_was_fitted_on(monkeypatch):
    X = _two_digit_dates()
    monkeypatch.setattr(frames, "_now", lambda: pd.Timestamp("2026-11-20"))
    prep = Prep().fit(X)
    assert prep.kind_of("when") == "datetime"
    before = prep.tree(X)
    monkeypatch.setattr(frames, "_now", lambda: pd.Timestamp("2028-01-20"))  # 4/7/28 is now ahead
    assert frames.parse_datetimes(X["when"]).dt.year[0] == 2028
    pd.testing.assert_frame_equal(prep.tree(X), before)  # still the 1928 it was fitted with


def test_the_date_is_kept_only_for_two_digit_years_and_old_models_read_today():
    iso = pd.DataFrame({"when": pd.date_range("2024-01-01", periods=60).strftime("%Y-%m-%d")})
    assert Prep().fit(iso)._date_now is None
    assert Prep().fit(_two_digit_dates())._date_now is not None
    prep = pickle.loads(pickle.dumps(Prep().fit(_two_digit_dates())))
    del prep.__dict__["_date_now"]  # a model pickled before the date was kept
    assert prep._date_now is None
    prep.tree(_two_digit_dates())


def test_date_strings_month_first_and_iso_are_not_read_day_first():
    iso = pd.Series(pd.date_range("2012-10-02", periods=300, freq="D").strftime("%Y-%m-%d"))
    us = pd.Series(pd.date_range("2012-10-02", periods=300, freq="D").strftime("%m/%d/%Y"))
    for column in (iso, us):
        prep = Prep().fit(pd.DataFrame({"n": RNG.normal(size=300), "d": column}))
        assert prep.kind_of("d") == "datetime" and prep.dayfirst == ()
        assert prep.tree(pd.DataFrame({"n": [0.0], "d": [column[1]]}))["f2"].tolist() == [10]


def test_the_hour_is_a_base_feature_only_for_dates_with_a_time():
    stamps = _stamps()
    days = pd.Series(pd.date_range("2012-10-02", periods=300, freq="D").strftime("%Y-%m-%d"))
    prep = Prep().fit(pd.DataFrame({"n": RNG.normal(size=300), "stamp": stamps, "day": days}))
    assert prep.timed == ("stamp",)
    assert "stamp__hour" in prep.feature_names and "day__hour" not in prep.feature_names
    hour = prep.tree(
        pd.DataFrame({"n": [0.0], "stamp": ["03-11-2012 10:00"], "day": ["2012-11-03"]})
    )
    assert hour[f"f{prep.feature_names.index('stamp__hour')}"].tolist() == [10.0]


def test_times_and_months_alone_are_not_dates():
    """Dated by today's clock they would shift between training and prediction."""
    times = pd.Series(["09:15:00", "17:40:00", "08:00:01", "23:59:59"] * 75)
    months = pd.Series(["Jan", "Feb", "Mar", "Apr", "May", "Jun"] * 50)
    prep = Prep().fit(pd.DataFrame({"n": RNG.normal(size=300), "t": times, "m": months}))
    assert prep.kind_of("t") != "datetime" and prep.kind_of("m") != "datetime"


def test_the_hour_is_not_repeated_by_the_date_parts_group():
    from fione.engine.features import DateParts

    df = pd.DataFrame({"n": RNG.normal(size=300), "stamp": _stamps()})
    prep = Prep().fit(df, groups=[DateParts(["stamp"], base_hours=("stamp",), base_calendar=True)])
    assert len(prep.feature_names) == len(set(prep.feature_names))
    assert "stamp__hour" in prep.feature_names and "stamp__week" in prep.feature_names


def _part(prep, df, part, column="d"):
    return prep.tree(df)[f"f{prep.feature_names.index(f'{column}__{part}')}"].tolist()


def test_the_day_and_the_week_of_the_year_are_base_features_of_dates():
    days = pd.Series(["2023-12-31", "2024-01-01", "2024-02-29", "2024-12-31", None])
    df = pd.DataFrame({"n": [1.0, 2.0, 3.0, 4.0, 5.0], "d": pd.to_datetime(days)})
    prep = Prep().fit(df)
    at = prep.feature_names.index("d__dayofweek")
    assert prep.feature_names[at + 1 : at + 3] == ["d__dayofyear", "d__week"]
    assert _part(prep, df, "dayofyear")[:4] == [365, 1, 60, 366]  # a leap year has a 366th day
    assert _part(prep, df, "week")[:4] == [52, 1, 9, 1]  # ISO weeks: 31 December 2024 is in week 1
    assert np.isnan(_part(prep, df, "dayofyear")[4]) and np.isnan(_part(prep, df, "week")[4])
    new = pd.DataFrame({"n": [0.0], "d": ["2025-03-01"]})  # a batch of text dates to predict
    assert _part(prep, new, "dayofyear") == [60] and _part(prep, new, "week") == [9]


def test_the_day_of_the_year_of_date_strings_follows_the_day_first_reading():
    df = pd.DataFrame({"n": RNG.normal(size=300), "stamp": _stamps()})
    prep = Prep().fit(df)
    one = pd.DataFrame({"n": [0.0], "stamp": ["03-11-2012 10:00"]})
    assert _part(prep, one, "dayofyear", "stamp") == [308]  # 3 November 2012, a leap year
    assert _part(prep, one, "week", "stamp") == [44]


def test_whole_number_dates_have_the_day_and_the_week_of_the_year_too():
    ints = pd.Series(pd.date_range("2014-10-21", periods=300).strftime("%Y%m%d").astype(int))
    prep = Prep().fit(pd.DataFrame({"n": RNG.normal(size=300), "d": ints}))
    assert "d__dayofyear" in prep.feature_names
    new = pd.DataFrame({"n": [0.0], "d": [20140301]})
    assert _part(prep, new, "dayofyear") == [60] and _part(prep, new, "week") == [9]


def test_the_date_parts_group_does_not_repeat_the_day_and_the_week_of_the_year():
    from fione.engine.features import DateParts

    df = pd.DataFrame({"n": RNG.normal(size=300), "stamp": _stamps()})
    group = DateParts(["stamp"], base_hours=("stamp",), base_calendar=True)
    names = group.fit(df).names
    assert "stamp__dayofyear" not in names and "stamp__week" not in names
    assert "stamp__is_weekend" in names
    assert {"stamp__dayofyear", "stamp__week"} <= set(DateParts(["stamp"]).fit(df).names)


def test_a_prep_fitted_before_the_calendar_parts_still_predicts_with_its_own_columns(monkeypatch):
    monkeypatch.setattr("fione.engine.prep.CALENDAR", False)
    ints = pd.Series(pd.date_range("2014-10-21", periods=300).strftime("%Y%m%d%H").astype(int))
    df = pd.DataFrame({"n": RNG.normal(size=300), "stamp": _stamps(), "i": ints})
    old = Prep().fit(df)
    monkeypatch.undo()
    del old.__dict__["calendar"]  # what a model saved before had no record of
    loaded = pickle.loads(pickle.dumps(old))
    assert not any(n.endswith(("__dayofyear", "__week")) for n in loaded.feature_names)
    assert prep_width(loaded, df) == len(loaded.feature_names)
    assert loaded.dense(df.head(3)).shape[1] == len(loaded.feature_names)
    assert loaded.linear(df.head(3)).shape[1] == loaded.linear_width
    # and the same data is read the new way by a new fit, which has two columns more per date
    assert len(Prep().fit(df).feature_names) == len(loaded.feature_names) + 4


def prep_width(prep, df):
    return prep.tree(df).shape[1]


def test_a_prep_pickled_without_dayfirst_still_loads():
    prep = Prep().fit(pd.DataFrame({"n": RNG.normal(size=300), "stamp": _stamps()}))
    del prep.__dict__["dayfirst"], prep.__dict__["timed"]
    loaded = pickle.loads(pickle.dumps(prep))
    assert loaded.dayfirst == () and loaded.timed == ()


@pytest.mark.parametrize(
    "df",
    [
        pd.DataFrame({"empty": [np.nan] * 5, "const": ["a"] * 5}),
        pd.DataFrame(index=range(5)),
    ],
)
def test_fit_without_usable_columns_raises_config_error(df):
    with pytest.raises(ConfigError, match="no usable feature columns"):
        Prep().fit(df)


def test_prep_pickles(tmp_path):
    prep = Prep().fit(_frame())
    joblib.dump(prep, tmp_path / "prep.joblib")
    clone = joblib.load(tmp_path / "prep.joblib")  # a file this test wrote itself
    df = _frame()
    pd.testing.assert_frame_equal(clone.tree(df), prep.tree(df))


# --- infer_task ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "task"),
    [
        (["a", "b"] * 50, "classification"),
        ([True, False] * 50, "classification"),
        ([0, 1] * 500, "classification"),
        (list(range(10)) * 100, "classification"),
        ([0.0, 1.0] * 500, "classification"),
        (list(range(30)) * 100, "regression"),
        (list(np.linspace(0, 1, 1000)), "regression"),
        ([0, 1] * 15, "regression"),  # 2 distinct / 30 rows is above the 0.05 ratio
    ],
)
def test_infer_task(values, task):
    assert infer_task(pd.Series(values)) == task


def test_infer_task_ignores_missing_values():
    assert infer_task(pd.Series([0, 1, None] * 400)) == "classification"


# --- validate_target ----------------------------------------------------------


def test_validate_target_encodes_classes_in_sorted_order():
    y, classes, nfolds = validate_target(pd.Series(["b", "a", "c"] * 10), "classification", 5)
    assert classes == ["a", "b", "c"]
    assert y.tolist()[:3] == [1, 0, 2]
    assert nfolds == 5


def test_validate_target_regression_returns_floats():
    y, classes, nfolds = validate_target(pd.Series(range(100)), "regression", 5)
    assert y.dtype == np.float64 and classes == [] and nfolds == 5


def test_validate_target_rejects_missing_values():
    with pytest.raises(ConfigError, match="target has missing values"):
        validate_target(pd.Series([1.0, None] * 10), "regression", 5)


def test_the_missing_target_error_names_the_condition_that_removes_those_rows():
    with pytest.raises(ConfigError, match="'sales is not empty'") as raised:
        validate_target(pd.Series([1.0, None] * 10, name="sales"), "regression", 5)
    assert raised.value.details == {"n": 10, "column": "sales"}
    assert "'sales is empty' gives them as a dataset to predict on" in str(raised.value)


def test_validate_target_rejects_single_value():
    with pytest.raises(ConfigError, match="single distinct value"):
        validate_target(pd.Series(["a"] * 20), "classification", 5)


def test_validate_target_rejects_too_few_rows():
    with pytest.raises(ConfigError, match="not enough rows"):
        validate_target(pd.Series([0, 1] * 4), "classification", 5)


def test_validate_target_names_classes_with_one_row():
    with pytest.raises(ConfigError, match="class 'rare' has only 1 row"):
        validate_target(pd.Series(["a", "b"] * 10 + ["rare"]), "classification", 5)


def test_validate_target_rejects_very_high_cardinality_classification():
    y = pd.Series([f"label-{i % 250}" for i in range(300)])
    with pytest.raises(ConfigError, match="250 distinct values") as raised:
        validate_target(y, "classification", 5)
    assert "regression" not in str(raised.value)  # a string target cannot be regressed
    assert "choose another column" in str(raised.value)


def test_validate_target_suggests_regression_for_high_cardinality_numbers():
    y = pd.Series([i % 250 for i in range(300)])
    with pytest.raises(ConfigError, match="250 distinct values.*use regression"):
        validate_target(y, "classification", 5)


def test_validate_target_rejects_non_numeric_regression():
    with pytest.raises(ConfigError, match="numeric"):
        validate_target(pd.Series(["a", "b"] * 10), "regression", 5)


def test_validate_target_reduces_folds_for_small_class_and_emits_event():
    events = []
    y = pd.Series(["a"] * 27 + ["b"] * 3)
    _, _, nfolds = validate_target(y, "classification", 5, emit=events.append)
    assert nfolds == 3
    assert [e.type for e in events] == ["notice"]
    assert events[0].data["nfolds_reduced_to"] == 3
    assert "smallest class has 3 rows" in events[0].data["reason"]


def test_validate_target_reduces_folds_for_few_rows():
    events = []
    _, _, nfolds = validate_target(pd.Series(range(30)), "regression", 10, emit=events.append)
    assert nfolds == 6
    assert events[0].data == {
        "message": "nfolds reduced to 6: only 30 rows",
        "nfolds_reduced_to": 6,
        "reason": "only 30 rows",
    }


def test_validate_target_keeps_folds_for_balanced_small_data():
    events = []
    _, _, nfolds = validate_target(pd.Series([0, 1] * 20), "classification", 5, emit=events.append)
    assert nfolds == 5 and events == []


@pytest.mark.parametrize(
    ("y", "task", "code", "details"),
    [
        (pd.Series([0, 1] * 4), "classification", "few_rows", {"n": 8, "min": 10}),
        (pd.Series([1.0, None] * 10), "regression", "missing", {"n": 10, "column": "target"}),
        (pd.Series(["a"] * 20), "classification", "single_value", {}),
        (pd.Series(["a", "b"] * 10), "regression", "not_numeric", {}),
        (pd.Series([1.0, np.inf] * 10), "regression", "infinite", {}),
        (
            pd.Series([i % 250 for i in range(300)]),
            "classification",
            "too_many_classes",
            {"n": 250},
        ),
        (
            pd.Series(["a", "b"] * 10 + ["rare"]),
            "classification",
            "single_row_class",
            {"label": "rare", "n": 1},
        ),
    ],
)
def test_a_refused_target_names_the_rule_it_breaks(y, task, code, details):
    """UIs say it in their own words from ``code`` and ``details``; the message is unchanged."""
    with pytest.raises(TargetError) as raised:
        validate_target(y, task, 5)
    assert (raised.value.code, raised.value.details) == (code, details)
    assert isinstance(raised.value, ConfigError)


def test_date_only_columns_are_read_as_dates():
    import datetime

    days = [datetime.date(2024, 1, 1) + datetime.timedelta(days=i) for i in range(30)]
    X = pd.DataFrame({"day": days, "x": np.arange(30.0)})
    X.loc[3, "day"] = None
    assert X["day"].dtype == object
    prep = Prep().fit(X)
    assert prep.kind_of("day") == "datetime"
    assert [n for n in prep.feature_names if n.startswith("day__")][-1] == "day__ordinal"
    tree = prep.tree(X)
    assert tree.shape == (30, len(prep.feature_names))
    assert tree.iloc[0, 0] == 2024 and tree.iloc[4, 2] == 5


def test_an_object_column_that_mixes_dates_and_text_is_not_a_date():
    import datetime

    values = [datetime.date(2024, 1, 1 + i % 28) for i in range(40)] + ["n/a"] * 3
    X = pd.DataFrame({"day": values, "x": np.arange(43.0)})
    assert Prep().fit(X).kind_of("day") == "category"


def _posts(n=120):
    subjects = {"space": "rocket orbit launch moon crew", "food": "bread cheese soup butter sauce"}
    rng = np.random.default_rng(1)
    labels = rng.choice(list(subjects), n)
    texts = [" ".join(rng.choice(subjects[label].split(), 7)) for label in labels]
    return pd.DataFrame(
        {"num": rng.normal(size=n), "post": texts, "code": [f"A{i}" for i in range(n)]}
    )


def test_prose_columns_are_the_ones_with_running_text():
    frame = _posts()
    frame["when"] = "2015-02-24 11:35:52 -0800"  # digits are not words
    frame.loc[0, "when"] = "2015-02-25 09:00:00 -0800"
    prep = Prep().fit(frame)
    assert prep.prose == ("post",)


def test_a_short_text_is_prose_only_when_its_values_are_mostly_different_words():
    n = 200
    rng = np.random.default_rng(2)
    words = ["red", "blue", "cotton", "leather", "bag", "shirt", "vintage", "small", "large"]
    frame = pd.DataFrame(
        {
            "num": rng.normal(size=n),
            # four words, mostly different: a product title
            "title": [" ".join(rng.choice(words, 4)) + f" {i}" for i in range(n)],
            # four words but few different values: a label
            "label": rng.choice(["Eastern Time (US Canada)", "Pacific Time (US Canada)"], n),
            # four letter runs of one or two letters, all different: a code
            "code": [f"C_ID_{i:04d}a{i % 7}b" for i in range(n)],
            # two words, all different: a name
            "person": [f"Ann{i} Lee" for i in range(n)],
        }
    )
    assert Prep().fit(frame).prose == ("title",)


def test_a_hex_id_is_not_prose_though_it_has_many_runs_of_letters():
    n = 300
    rng = np.random.default_rng(4)
    ids = ["".join(rng.choice(list("0123456789abcdef"), 32)) for _ in range(n)]
    sentences = [f"Spacious sunny apartment number {i} near the park and subway" for i in range(n)]
    frame = pd.DataFrame(
        {
            "manager": ids,
            "building": rng.choice(ids[:100], n),  # an id that repeats
            "description": sentences,
            "code": [f"C_ID_{i}a" for i in range(n)],
        }
    )
    assert pd.Series(ids).str.findall(r"[a-f]+").str.len().median() >= 5  # looks like words
    assert Prep().fit(frame).prose == ("description",)


def test_a_label_with_hundreds_of_levels_is_not_prose_though_its_first_rows_look_different():
    n = 5000
    levels = [f"fraud_Shop{i}-Toy" for i in range(600)]  # three words each
    frame = pd.DataFrame({"merchant": [levels[i % 600] for i in range(n)], "num": range(n)})
    first = frame["merchant"].head(1000)
    assert first.nunique() > 0.5 * len(first)  # all different, to look at 1,000 rows
    assert Prep().fit(frame).prose == ()


def test_a_notation_of_varying_length_is_text_but_an_id_of_one_length_is_not():
    n = 300
    rng = np.random.default_rng(5)
    smiles = ["".join(rng.choice(list("CNO=()1c"), rng.integers(10, 90))) for _ in range(n)]
    ids = ["".join(rng.choice(list("0123456789abcdef"), 24)) for _ in range(n)]
    frame = pd.DataFrame({"smiles": smiles, "id": ids, "num": rng.normal(size=n)})
    assert Prep().fit(frame).prose == ("smiles",)
    # a notation that repeats is a label
    frame["smiles"] = rng.choice(smiles[:20], n)
    assert Prep().fit(frame).prose == ()


def _aligned_dna(n=300, length=297, seed=8):
    """One region of DNA in every row: one length, a few point differences and ambiguity codes."""
    rng = np.random.default_rng(seed)
    base = rng.choice(list("ACGT"), length)
    rows = []
    for _ in range(n):
        seq = base.copy()
        at = rng.choice(length, 12, replace=False)
        seq[at] = rng.choice(list("ACGTRYKMN"), 12)
        rows.append("".join(seq))
    return pd.Series(rows)


def test_an_aligned_sequence_of_one_length_is_a_notation_but_a_long_hash_is_not():
    import base64
    import hashlib

    dna = _aligned_dna()
    assert dna.str.len().std() == 0 and dna.nunique() == len(dna)
    assert is_notation(dna) and is_prose(dna)
    rng = np.random.default_rng(9)
    hashes = {
        "hex128": [hashlib.sha512(rng.bytes(8)).hexdigest() for _ in range(300)],
        "base64_172": [base64.b64encode(rng.bytes(128)).decode() for _ in range(300)],
        "sha256": [hashlib.sha256(rng.bytes(8)).hexdigest() for _ in range(300)],
    }
    assert {len(v[0]) for v in hashes.values()} == {128, 172, 64}
    assert not any(is_notation(pd.Series(v)) for v in hashes.values())


def test_columns_of_number_lists_are_told_from_text_and_strings():
    rng = np.random.default_rng(10)
    flat = pd.Series([str(rng.integers(0, 9, rng.integers(2, 9)).tolist()) for _ in range(200)])
    frames = pd.Series(
        [str(rng.integers(0, 256, (rng.integers(3, 6), 4)).tolist()) for _ in range(200)]
    )
    assert number_list_shape(flat) == (1, 0) and number_list_shape(frames) == (2, 4)
    tags = pd.Series([f'["pool", "garden", "room {i}"]' for i in range(200)])
    ragged = pd.Series(["[[1, 2], [3]]"] * 200)
    words = pd.Series([f"a list of {i} words" for i in range(200)])
    assert not any(number_list_shape(s) for s in (tags, ragged, words))
    frame = pd.DataFrame({"emb": frames, "x": rng.normal(size=200)})
    prep = Prep().fit(frame)
    assert prep.lists == ("emb",) and prep.prose == ()


def test_a_null_in_a_list_of_numbers_is_a_missing_number():
    rng = np.random.default_rng(11)
    values = [rng.integers(-90, 90, rng.integers(20, 90)).tolist() for _ in range(200)]
    for row in values[:12]:  # 6% of the rows have a gap, as a reading left blank
        row[3] = None
    gaps = pd.Series([json.dumps(v) for v in values])
    assert number_list_shape(gaps) == (1, 0)
    frames = [rng.integers(0, 9, (3, 2)).tolist() for _ in range(200)]
    frames[0][1][0] = None
    assert number_list_shape(pd.Series([json.dumps(f) for f in frames])) == (2, 2)
    nothing = pd.Series(["[null, null]"] * 200)  # no number at all: no list of numbers
    assert number_list_shape(nothing) is None


def test_codes_of_one_shape_and_unspaced_sentences_are_told_apart():
    import hashlib
    import uuid

    n = 400
    rng = np.random.default_rng(6)
    word = lambda k: "".join(rng.choice(list("abcdefghijklmnopqrstuvwxyz0123456789"), k))  # noqa: E731
    not_text = {
        "uuid": [str(uuid.uuid4()) for _ in range(n)],
        "hash": [hashlib.md5(word(8).encode()).hexdigest() for _ in range(n)],
        "email": [f"{word(rng.integers(4, 12))}@{word(rng.integers(4, 9))}.com" for _ in range(n)],
        "path": [
            f"/data/{word(rng.integers(3, 9))}/{word(rng.integers(3, 15))}.csv" for _ in range(n)
        ],
        "key": [
            f"A_{rng.integers(1, 99)}_x_2016-0{rng.integers(1, 9)}-{rng.integers(10, 28)}"
            for _ in range(n)
        ],
        # one length and shorter than an aligned sequence (ALIGNED_LENGTH): a code
        "fixed_code": ["".join(rng.choice(list("ACGT"), 60)) for _ in range(n)],
    }
    sentences = list("今日は天気がとても良いので公園へ散歩に行きました私猫犬学校先生")
    text = {
        "sentence": ["".join(rng.choice(sentences, rng.integers(20, 80))) for _ in range(n)],
        "sequence": ["".join(rng.choice(list("ACGT"), rng.integers(30, 200))) for _ in range(n)],
        # one length, but long and in a few letters: a sequence (aligned, or of a fixed region)
        "fixed_sequence": ["".join(rng.choice(list("ACGT"), 100)) for _ in range(n)],
    }
    assert not any(is_notation(pd.Series(v)) for v in not_text.values())
    assert all(is_notation(pd.Series(v)) for v in text.values())


def test_a_search_query_that_repeats_is_prose_and_still_read_as_levels():
    n = 6000
    rng = np.random.default_rng(3)
    words = [f"tool{w}" for w in "abcdefghijklmnopqrstuvwxyz"]
    pool = [" ".join(rng.choice(words, 3)) for _ in range(1500)]  # 1,500 queries, each repeated
    frame = pd.DataFrame({"query": rng.choice(pool, n), "num": rng.normal(size=n)})
    assert frame["query"].nunique() < 0.5 * n
    prep = Prep().fit(frame)
    assert prep.prose == ("query",)
    assert "query" in prep._level_at.values()  # the whole query is a level too
    # a label that repeats with a few hundred levels stays a label
    few = pd.DataFrame({"label": rng.choice(pool[:300], n), "num": rng.normal(size=n)})
    assert Prep().fit(few).prose == ()


def _parts_after_sentences(n=3000, parts=1200):
    """Every value different: ``parts`` parts of one or two words first, then sentences, as a
    file of phrases is sorted when each sentence is followed by its short parts."""
    rng = np.random.default_rng(7)
    words = ["film", "story", "actor", "scene", "funny", "dull", "moving", "plot", "cast"]
    short = [" ".join(rng.choice(words, 1 + i % 2)) + f" {i}" for i in range(parts)]
    long = [" ".join(rng.choice(words, 9)) + f" {i}" for i in range(n - parts)]
    return pd.Series(short + long)


def test_a_text_is_judged_on_values_spread_over_the_column_not_on_its_first_rows():
    phrases = _parts_after_sentences()
    assert not is_prose(phrases.head(1000))  # its first rows alone look like short labels
    assert is_prose(phrases)
    frame = pd.DataFrame({"phrase": phrases, "num": RNG.normal(size=len(phrases))})
    assert Prep().fit(frame).prose == ("phrase",)


def test_a_name_of_three_words_that_is_different_in_every_row_is_prose():
    n = 300
    surnames = ["Braund", "Cumings", "Heikkinen", "Futrelle", "Allen", "Moran", "McCarthy"]
    names = [f"{surnames[i % 7]}{i}, Mr. Owen Harris" for i in range(n)]
    frame = pd.DataFrame({"name": names, "num": range(n)})
    assert Prep().fit(frame).prose == ("name",)


def test_text_view_is_the_linear_view_plus_the_text_of_each_prose_column():
    frame = _posts()
    frame.loc[3, "post"] = None
    prep = Prep().fit(frame)
    view = prep.text(frame)
    linear = prep.linear(frame)
    at = prep.feature_names.index("post")
    name = f"f{at}_t"
    kept = [c for c in linear.columns if int(c[1:].split("_")[0]) != at]  # nothing of the text
    assert list(view.columns) == [*kept, name]
    assert view[name].iloc[0] == frame["post"].iloc[0] and view[name].iloc[3] == ""
    assert Prep().fit(frame.drop(columns=["post"])).prose == ()


# --- frequency encoding of unseen values ----------------------------------------------


def _names(n, start=0):
    """Near-unique strings: most values occur once, every twentieth twice."""
    return [f"name-{start + i // 2 if i % 20 == 0 else start + i}" for i in range(n)]


def _repeated(n=5200, start=0):
    """260 levels, each in 20 rows: no value is seen once."""
    return [f"level-{start + i % 260}" for i in range(n)]


def _with(values, n):
    return pd.DataFrame({"x": RNG.normal(size=n), "name": values})


def test_an_unseen_string_gets_the_share_of_the_rarest_value_in_every_view():
    train = _with(_names(1000), 1000)
    prep = Prep().fit(train)
    new = pd.DataFrame({"x": [0.0, 0.0, 0.0], "name": ["new-1", "new-2", None]})
    at = prep.feature_names.index("name")
    rarest = 1 / len(train)  # a value seen once
    for view in (prep.tree(new), prep.dense(new)):
        assert view.iloc[:2, at].tolist() == [rarest, rarest]
    assert np.isnan(prep.tree(new).iloc[2, at])  # missing stays missing
    assert prep.dense(new).iloc[2, at] == prep._medians[f"f{at}"]
    repeating = _with(_repeated(), 5200)
    assert Prep().fit(repeating)._unseen == {"name": 20 / 5200}


@pytest.mark.parametrize(
    ("train", "new"),
    [
        (_with(_names(1000), 1000), _with([f"new-{i}" for i in range(500)], 500)),
        (_with(_repeated(), 5200), _with([f"new-{i}" for i in range(500)], 500)),
    ],
    ids=["near-unique", "every-level-repeats"],
)
def test_unseen_strings_stay_inside_the_training_range_of_the_linear_and_dense_views(train, new):
    prep = Prep().fit(train)
    at = prep.feature_names.index("name")
    seen, fresh = prep.linear(train)[f"f{at}"], prep.linear(new)[f"f{at}"]
    assert fresh.min() >= seen.min() and fresh.max() <= seen.max()
    assert fresh.abs().max() < 4  # far from the clip at LINEAR_CLIP
    dense_seen, dense_new = prep.dense(train)[f"f{at}"], prep.dense(new)[f"f{at}"]
    assert dense_new.min() >= dense_seen.min() and dense_new.max() <= dense_seen.max()


def test_a_linear_model_of_unrelated_names_predicts_all_new_names_like_old_ones():
    from sklearn.linear_model import LogisticRegression

    n = 2000
    train = pd.DataFrame({"name": _names(n)})
    y = RNG.integers(0, 2, n)  # unrelated to the name
    prep = Prep().fit(train)
    model = LogisticRegression().fit(prep.linear(train), y)
    old = model.predict_proba(prep.linear(train))[:, 1]
    new = model.predict_proba(prep.linear(pd.DataFrame({"name": _names(n, start=10**6)})))[:, 1]
    assert abs(new.mean() - old.mean()) < 0.02


def test_views_without_frequency_columns_do_not_read_the_unseen_share():
    frame = _frame().drop(columns=["ids"])
    prep = Prep().fit(frame)
    assert prep.frequencies == {} and prep._unseen == {}
    views = [prep.tree(frame), prep.catboost(frame), prep.dense(frame), prep.linear(frame)]
    del prep.__dict__["_unseen"]  # what a model pickled without the field looks like
    again = [prep.tree(frame), prep.catboost(frame), prep.dense(frame), prep.linear(frame)]
    for view, same in zip(views, again, strict=True):
        pd.testing.assert_frame_equal(view, same)


def test_a_prep_pickled_without_the_unseen_share_still_loads_and_keeps_zero():
    train = _with(_names(1000), 1000)
    prep = Prep().fit(train)
    assert prep._unseen == {"name": 1 / len(train)}
    del prep.__dict__["_unseen"]
    loaded = pickle.loads(pickle.dumps(prep))
    assert loaded._unseen == {}
    new = pd.DataFrame({"x": [0.0], "name": ["new-1"]})
    assert loaded.tree(new).iloc[0, loaded.feature_names.index("name")] == 0.0


def _days(start, n):
    return pd.DataFrame({"when": pd.date_range(start, periods=n).strftime("%Y-%m-%d")})


def _ordinal_in_linear_view(prep, frame):
    position = f"f{prep.feature_names.index('when__ordinal')}"
    return position in prep.linear(frame).columns


def test_the_linear_view_has_no_epoch_seconds_when_the_year_is_the_same_on_every_row():
    year = _days("2016-01-01", 360)
    prep = Prep().fit(year)
    assert not _ordinal_in_linear_view(prep, year)
    assert "when__ordinal" in prep.feature_names
    assert prep.tree(year).shape[1] == len(prep.feature_names)  # trees keep every part
    assert prep.linear(year).shape[1] == prep.linear_width


def test_the_linear_view_keeps_epoch_seconds_when_the_data_covers_two_years():
    two = _days("2015-07-01", 500)
    assert _ordinal_in_linear_view(Prep().fit(two), two)


def test_a_linear_model_fitted_within_one_year_stays_in_range_in_the_next_january():
    from sklearn.linear_model import Ridge

    year = _days("2016-01-01", 360)
    month = pd.to_datetime(year["when"]).dt.month.to_numpy()
    y = 2.0 + 0.3 * np.sin(month * np.pi / 6)
    prep = Prep().fit(year)
    model = Ridge(alpha=1e-3).fit(prep.linear(year), y)
    ahead = prep.linear(_days("2017-01-01", 31))
    assert np.abs(model.predict(ahead)).max() < 5  # with the epoch seconds it is about -17


def _unix(start, n, step=86_400, seed=0):
    """A column of Unix seconds (whole numbers), the rows in a random order, and a number."""
    rng = np.random.default_rng(seed)
    first = int(pd.Timestamp(start).timestamp())
    seconds = first + rng.integers(0, n * step, 1200)
    return pd.DataFrame({"when": seconds.astype("int64"), "x": rng.normal(size=1200)})


def _raw_in_linear_view(prep, frame, column="when"):
    return f"f{prep.feature_names.index(column)}" in prep.linear(frame).columns


def test_the_linear_view_has_no_unix_seconds_when_the_year_is_the_same_on_every_row():
    year = _unix("2016-01-01", 300)
    prep = Prep().fit(year)
    assert prep.integer_dates == {"when": "unix_s"}
    assert not _raw_in_linear_view(prep, year)
    assert "when" in prep.feature_names and prep.tree(year).shape[1] == len(prep.feature_names)
    assert prep.linear(year).shape[1] == prep.linear_width


def test_the_linear_view_keeps_unix_seconds_when_the_data_covers_two_years():
    two = _unix("2015-07-01", 500)
    assert _raw_in_linear_view(Prep().fit(two), two)


def test_a_linear_model_fitted_within_one_year_stays_in_range_for_later_unix_times():
    from sklearn.linear_model import Ridge

    year = _unix("2016-01-01", 300)
    month = pd.to_datetime(year["when"], unit="s").dt.month.to_numpy()
    y = 2.0 + 0.3 * np.sin(month * np.pi / 6)
    prep = Prep().fit(year)
    model = Ridge(alpha=1e-3).fit(prep.linear(year), y)
    ahead = prep.linear(_unix("2018-01-01", 200, seed=1))  # two years on
    assert np.abs(model.predict(ahead)).max() < 5  # with the seconds themselves it is far out


def test_the_linear_view_of_a_time_column_of_unix_seconds_has_neither_the_seconds_nor_the_year():
    two = _unix("2015-07-01", 500)
    two["counter"] = (two["when"] - two["when"].min()) // 86_400  # moves with the time
    prep = Prep().fit(two, trend="when")
    assert prep.trend_column == "when"
    assert not _raw_in_linear_view(prep, two)
    assert f"f{prep.feature_names.index('when__year')}" not in prep.linear(two).columns
    plain = Prep().fit(two)  # without a time column the seconds and the year stay
    assert _raw_in_linear_view(plain, two)
    assert f"f{plain.feature_names.index('when__year')}" in plain.linear(two).columns


def _ymd(start, n, seed=0):
    """A column of dates written as whole numbers (20160131), in a random order, and a number."""
    rng = np.random.default_rng(seed)
    days = pd.Timestamp(start) + pd.to_timedelta(rng.integers(0, n, 1200), unit="D")
    return pd.DataFrame(
        {"when": days.strftime("%Y%m%d").astype("int64"), "x": rng.normal(size=1200)}
    )


def test_a_whole_number_date_of_one_year_has_no_number_in_the_linear_view_and_stays_in_range():
    from sklearn.linear_model import Ridge

    year = _ymd("2016-01-01", 300)
    prep = Prep().fit(year)
    assert prep.integer_dates == {"when": "%Y%m%d"}
    assert not _raw_in_linear_view(prep, year)
    assert "when" in prep.feature_names and prep.tree(year).shape[1] == len(prep.feature_names)
    month = pd.to_datetime(year["when"].astype(str)).dt.month.to_numpy()
    y = 2.0 + 0.3 * np.sin(month * np.pi / 6)
    model = Ridge(alpha=1e-3).fit(prep.linear(year), y)
    ahead = prep.linear(_ymd("2018-01-01", 200, seed=1))
    assert np.abs(model.predict(ahead)).max() < 5
    two = _ymd("2015-07-01", 500)
    assert _raw_in_linear_view(Prep().fit(two), two)  # two years: the number stays


def test_the_linear_view_of_a_whole_number_date_time_column_has_neither_the_number_nor_the_year():
    two = _ymd("2015-07-01", 500)
    two["counter"] = (pd.to_datetime(two["when"].astype(str)) - pd.Timestamp("2015-07-01")).dt.days
    prep = Prep().fit(two, trend="when")
    assert prep.trend_column == "when"
    assert not _raw_in_linear_view(prep, two)
    assert f"f{prep.feature_names.index('when__year')}" not in prep.linear(two).columns
    assert _raw_in_linear_view(Prep().fit(two), two)


def test_unix_milliseconds_of_one_year_have_no_number_in_the_linear_view():
    year = _unix("2016-01-01", 300)
    year["when"] = year["when"] * 1000
    prep = Prep().fit(year)
    assert prep.integer_dates == {"when": "unix_ms"}
    assert not _raw_in_linear_view(prep, year)


def _window(kind, start, span, n=3000, seed=0):
    """A date column of ``span`` seconds from ``start`` (Unix seconds, datetimes or whole-number
    days), sorted, a number, and a target that grows with the time."""
    rng = np.random.default_rng(seed)
    seconds = np.sort(int(pd.Timestamp(start).timestamp()) + rng.integers(0, span, n))
    if kind == "datetime":
        when = pd.to_datetime(seconds, unit="s")
    elif kind == "days":
        when = pd.to_datetime(seconds, unit="s").strftime("%Y%m%d").astype("int64")
    else:
        when = seconds
    x = rng.normal(size=n)
    y = (seconds - seconds[0]) / span * 3 + 0.5 * x + rng.normal(0, 0.3, n)
    return pd.DataFrame({"when": when, "x": x}), y


def _later_rows_r2(frame, y, dropped):
    from sklearn.linear_model import Ridge
    from sklearn.metrics import r2_score

    first = np.arange(len(frame)) < 2400  # the later rows are held out
    prep = Prep().fit(frame[first])
    assert bool(prep._no_trend) == dropped
    model = Ridge(alpha=1e-3).fit(prep.linear(frame[first]), y[first])
    return r2_score(y[~first], model.predict(prep.linear(frame[~first])))


@pytest.mark.parametrize("kind", ["unix", "datetime"])
@pytest.mark.parametrize(
    "start",
    ["2017-07-14 02:40", "2017-07-14 23:30", "2017-07-31 23:30"],
    ids=["an hour", "an hour across midnight", "an hour across a month end"],
)
def test_a_date_column_less_than_a_day_apart_keeps_its_number_in_the_linear_view(kind, start):
    frame, y = _window(kind, start, 3600)
    assert _later_rows_r2(frame, y, dropped=False) > 0.5  # below zero without the number


@pytest.mark.parametrize("kind", ["unix", "datetime", "days"])
def test_a_date_column_weeks_apart_in_one_month_has_no_number_in_the_linear_view(kind):
    frame, y = _window(kind, "2017-07-02", 18 * 86_400)
    assert _later_rows_r2(frame, y, dropped=True) > 0.5


def test_epoch_seconds_are_found_by_position_not_by_a_column_name():
    year = _days("2016-01-01", 360)
    year.insert(0, "when__year", np.where(np.arange(360) < 180, 2000, 2001))  # a user column
    prep = Prep().fit(year)
    assert not _ordinal_in_linear_view(prep, year)


def test_a_view_of_very_many_columns_is_joined_into_few_blocks_so_slicing_rows_stays_fast():
    X = pd.DataFrame(RNG.normal(size=(30, 2100)), columns=[f"c{i}" for i in range(2100)])
    X["flag"] = RNG.choice([True, False], size=30)
    X["when"] = pd.date_range("2024-01-01", periods=30, freq="D")
    prep = Prep().fit(X)
    for view in (prep.tree(X), prep.catboost(X), prep.dense(X)):
        assert view._mgr.nblocks < 10  # a block per column took 0.5 s per slice at 50,000


def test_whole_numbers_that_all_read_as_dates_are_found_and_other_numbers_are_not():
    rng = np.random.default_rng(0)
    days = pd.Timestamp("2021-01-01") + pd.to_timedelta(rng.integers(0, 400, 500), unit="D")
    ymd = days.strftime("%Y%m%d").astype("int64")
    assert integer_date_format(pd.Series(ymd)) == "%Y%m%d"
    hours = pd.Timestamp("2014-10-21") + pd.to_timedelta(rng.integers(0, 240, 500), unit="h")
    assert integer_date_format(pd.Series(hours.strftime("%y%m%d%H").astype("int64"))) == "%y%m%d%H"
    assert integer_date_format(pd.Series(hours.strftime("%Y%m%d%H").astype("int64"))) == "%Y%m%d%H"
    seconds = pd.Timestamp("2014-10-21") + pd.to_timedelta(rng.integers(0, 900_000, 500), unit="s")
    assert integer_date_format(pd.Series(seconds.strftime("%Y%m%d%H%M%S").astype("int64"))) == (
        "%Y%m%d%H%M%S"
    )
    ids = rng.integers(10**13, 10**14 - 1, 500)
    assert integer_date_format(pd.Series(ids)) is None  # 14-digit ids that are not clocks
    assert integer_date_format(pd.Series(rng.integers(10_000_000, 99_999_999, 500))) is None  # ids
    assert integer_date_format(pd.Series(rng.integers(0, 50, 500))) is None  # small numbers
    assert integer_date_format(pd.Series(ymd[:5].repeat(100))) is None  # five values: codes
    assert integer_date_format(pd.Series(ymd.astype(float))) is None  # only integer columns


def test_whole_numbers_that_are_unix_seconds_or_milliseconds_are_found_and_ids_are_not():
    rng = np.random.default_rng(0)
    seconds = 1_600_000_000 + np.sort(rng.integers(0, 30 * 86_400, 500))
    assert integer_date_format(pd.Series(seconds)) == "unix_s"
    assert integer_date_format(pd.Series(seconds * 1000 + 123)) == "unix_ms"
    assert integer_date_format(pd.Series(seconds[:5].repeat(100))) is None  # five values: codes
    assert integer_date_format(pd.Series(seconds.astype(float))) is None  # only integer columns
    # outside 2000 to 2100: ten digits that are no time, and ids or amounts of other sizes
    assert integer_date_format(pd.Series(rng.integers(100_000_000, 900_000_000, 500))) is None
    assert integer_date_format(pd.Series(rng.integers(4_200_000_000, 9_000_000_000, 500))) is None
    assert (
        integer_date_format(pd.Series(rng.integers(4_200_000_000_000, 9_000_000_000_000, 500)))
        is None
    )
    assert integer_date_format(pd.Series(rng.integers(10**11, 10**12, 500))) is None
    assert integer_date_format(pd.Series(rng.integers(10**15, 10**16, 500))) is None
    ids = np.unique(rng.integers(1_000_000_000, 4_100_000_000, 500))
    assert integer_date_format(pd.Series(ids)) is None  # unique ids spread over 98 years
    assert integer_date_format(pd.Series(ids * 1000)) is None
    for years in (1, 10):
        spread = 1_300_000_000 + rng.integers(0, years * 365 * 86_400, 500)
        assert integer_date_format(pd.Series(spread)) == "unix_s"
        assert integer_date_format(pd.Series(spread * 1000)) == "unix_ms"
    mixed = seconds.copy()
    mixed[0] = 1_000  # one value outside the range
    assert integer_date_format(pd.Series(mixed)) is None


def test_a_whole_number_date_column_keeps_its_number_and_gets_the_parts_of_the_date():
    rng = np.random.default_rng(0)
    when = pd.Timestamp("2014-10-21") + pd.to_timedelta(rng.integers(0, 240, 500), unit="h")
    X = pd.DataFrame({"hour": when.strftime("%y%m%d%H").astype("int64"), "x": rng.normal(size=500)})
    prep = Prep().fit(X)
    assert prep.kind_of("hour") == "numeric" and prep.integer_dates == {"hour": "%y%m%d%H"}
    names = [n for n in prep.feature_names if n.startswith("hour")]
    parts = ("year", "month", "day", "dayofweek", "dayofyear", "week", "hour")
    assert names == ["hour", *(f"hour__{p}" for p in parts)]
    tree = prep.tree(X)
    assert tree.shape[1] == len(prep.feature_names) == len(prep.sources)
    assert tree.iloc[:, 1:8].to_numpy().tolist() == [
        [t.year, t.month, t.day, t.day_of_week, t.day_of_year, t.isocalendar().week, t.hour]
        for t in when
    ]
    # rows to predict: a missing value, a number that is no date and a float column
    new = pd.DataFrame({"hour": [14102103.0, np.nan, 14139999.0], "x": [0.0, 0.0, 0.0]})
    parts = prep.tree(new).iloc[:, 1:8]
    assert parts.iloc[0].tolist() == [2014, 10, 21, 1, 294, 43, 3]
    assert parts.iloc[1:].isna().all().all()


def test_a_date_only_and_a_unix_column_get_parts_and_other_whole_numbers_get_none():
    rng = np.random.default_rng(0)
    days = pd.Timestamp("2021-01-01") + pd.to_timedelta(rng.integers(0, 400, 500), unit="D")
    seconds = 1_600_000_000 + np.sort(rng.integers(0, 30 * 86_400, 500))
    X = pd.DataFrame(
        {
            "day": days.strftime("%Y%m%d").astype("int64"),
            "unix": seconds,
            "id": rng.integers(10_000_000, 99_999_999, 500),
            "count": rng.integers(0, 50, 500),
        }
    )
    prep = Prep().fit(X)
    assert prep.integer_dates == {"day": "%Y%m%d", "unix": "unix_s"}
    assert [n for n in prep.feature_names if n.startswith("day")] == [
        "day",
        "day__year",
        "day__month",
        "day__day",
        "day__dayofweek",
        "day__dayofyear",
        "day__week",
    ]
    assert "unix__hour" in prep.feature_names
    assert not [n for n in prep.feature_names if n.startswith(("id__", "count__"))]
    frame = prep.tree(X)
    unix = pd.to_datetime(seconds, unit="s")
    assert frame[f"f{prep.feature_names.index('unix__hour')}"].tolist() == list(unix.hour)


def test_a_model_saved_before_whole_number_dates_were_expanded_still_loads():
    X = pd.DataFrame({"a": np.arange(30.0), "b": np.arange(30.0) ** 2})
    prep = Prep().fit(X)
    del prep.__dict__["integer_dates"]
    assert prep.integer_dates == {} and prep.tree(X).shape[1] == 2


def test_emptier_reports_a_column_filled_in_training_and_mostly_empty_in_new_rows():
    rng = np.random.default_rng(0)
    n = 200
    df = pd.DataFrame(
        {
            "lag": rng.normal(size=n),
            "sparse": np.where(rng.random(n) < 0.3, 1.0, np.nan),
            "c": rng.choice(["a", "b"], n),
            "n": rng.normal(size=n),
        }
    )
    prep = Prep().fit(df)
    assert prep.fill["lag"] == 1.0 and 0.1 < prep.fill["sparse"] < 0.5
    new = df.head(50).assign(lag=np.nan, sparse=np.nan, c=None)
    found = prep.emptier(new)
    # "sparse" was never well filled; the others lost everything
    assert [column for column, _, _ in found] == ["lag", "c"]
    assert all(trained == 1.0 and now == 0.0 for _, trained, now in found)
    assert prep.emptier(df.head(9).assign(lag=np.nan)) == []  # too few rows to say
    assert prep.emptier(df) == []


def test_outside_reports_a_number_input_whose_new_values_leave_the_training_range():
    rng = np.random.default_rng(0)
    n = 200
    df = pd.DataFrame(
        {
            "size": rng.uniform(1, 5, n),
            "rate": rng.uniform(0, 1, n),
            "c": rng.choice(["a", "b"], n),
            "day": np.arange(n),  # the time of a time split: later rows lie beyond it by design
        }
    )
    prep = Prep().fit(df, trend="day")
    assert prep.ranges["size"] == (df["size"].min(), df["size"].max())
    assert "c" not in prep.ranges and "day" not in prep.ranges
    new = df.head(50).assign(day=np.arange(1000, 1050))
    new.loc[:9, "size"] = 9.0  # 20% of the rows above the largest training value
    new.loc[:1, "rate"] = -1.0  # 4%: under the threshold
    found = prep.outside(new)
    assert [(column, share) for column, share, _, _ in found] == [("size", 0.2)]
    assert found[0][2:] == prep.ranges["size"]
    assert prep.outside(new.head(9)) == []  # too few rows to say
    assert prep.outside(df) == []


def _ages(n=300, seed=0):
    rng = np.random.default_rng(seed)
    ages = ["3 weeks", "2 months", "1 year", "2 years", "10 years", "5 days", "1 month", "4 years"]
    return pd.DataFrame(
        {
            "age": rng.choice(ages + [None], n),
            "n": rng.normal(size=n),
            "c": rng.choice(["a", "b"], n),
        }
    )


def test_a_text_column_of_durations_is_read_as_a_number_of_days():
    df = _ages()
    prep = Prep().fit(df)
    assert dict(prep._plan)["age"] == "duration"
    assert prep.kind_of("age") == "category"  # as far as the rest of the engine can tell, a text
    assert "age" not in prep.numeric_columns
    days = prep.tree(df)["f0"]
    expected = {"3 weeks": 21, "2 months": 60.875, "1 year": 365.25, "2 years": 730.5}
    for text, value in expected.items():
        assert days[df["age"] == text].iloc[0] == pytest.approx(value)
    assert days[df["age"].isna()].isna().all()
    for view in (prep.tree(df), prep.dense(df), prep.catboost(df)):
        assert list(view.columns) == list(prep.tree(df).columns)
    assert prep.linear(df).shape[0] == len(df)


def test_durations_in_new_rows_are_read_the_same_and_odd_values_are_missing():
    prep = Prep().fit(_ages())
    new = pd.DataFrame({"age": ["2 YEARS", " 1 year ", "soon", None], "n": 0.0, "c": "a"})
    assert prep.tree(new)["f0"].tolist()[:2] == pytest.approx([730.5, 365.25])
    assert prep.tree(new)["f0"].isna().tolist()[2:] == [True, True]


def test_a_text_column_is_not_durations_unless_nearly_all_of_it_is():
    rng = np.random.default_rng(1)
    mostly = rng.choice(["1 year", "2 years", "3 years", "unknown", "a long free text here"], 200)
    assert (
        Prep().fit(pd.DataFrame({"age": mostly, "n": rng.normal(size=200)}))._plan[0][1]
        != "duration"
    )
    few = pd.DataFrame({"age": rng.choice(["1 year", "2 years"], 200), "n": rng.normal(size=200)})
    assert dict(Prep().fit(few)._plan)["age"] != "duration"  # two values are a flag already


def _wide_text_frame(n=200, blocks=60):
    """Numeric, few-level and prose columns mixed, so that the views drop columns from the middle
    of the linear view and add more than a hundred."""
    rng = np.random.default_rng(2)
    words = ["red fox runs", "blue sky above", "old man walks", "a cat sat"]
    columns = {}
    for i in range(blocks):
        values = rng.normal(size=n)
        values[rng.random(n) < 0.1] = np.nan
        columns[f"n{i}"] = values
        columns[f"c{i}"] = rng.choice(["a", "b", "c", None], n)
        if i in (0, blocks // 2, blocks - 1):
            columns[f"post{i}"] = [
                " ".join(rng.choice(words, 4)) + str(rng.integers(10**6)) for _ in range(n)
            ]
    return pd.DataFrame(columns)


def test_the_text_and_level_views_add_their_columns_in_order_without_a_fragmentation_warning():
    frame = _wide_text_frame()
    prep = Prep().fit(frame)
    assert len(prep.prose) == 3
    with warnings.catch_warnings():
        warnings.simplefilter("error", pd.errors.PerformanceWarning)
        text, levels = prep.text(frame), prep.levels(frame)
    linear = prep.linear(frame)
    spots = {prep.feature_names.index(c): c for c in prep.prose}
    kept = [c for c in linear.columns if int(c[1:].split("_")[0]) not in spots]
    assert list(text.columns) == [*kept, *(f"f{at}_t" for at in spots)]
    for at, column in spots.items():
        expected = frame[column].astype(str).where(frame[column].notna()).fillna("")
        pd.testing.assert_series_equal(text[f"f{at}_t"], expected.rename(f"f{at}_t"))
    pd.testing.assert_frame_equal(text[kept], linear[kept])
    level_names = list(prep._level_at)
    assert list(levels.columns)[-len(level_names) :] == level_names
    assert (levels[level_names].dtypes == text[f"f{next(iter(spots))}_t"].dtype).all()
    assert levels[level_names[0]].isin(["a", "b", "c", "__na__"]).all()


def test_the_date_columns_of_one_fit_are_not_shared_with_another_prep():
    rng = np.random.default_rng(0)
    when = pd.Timestamp("2014-10-21") + pd.to_timedelta(rng.integers(0, 240, 500), unit="h")
    dates = pd.DataFrame(
        {"c": when.strftime("%y%m%d%H").astype("int64"), "x": rng.normal(size=500)}
    )
    plain = pd.DataFrame({"c": rng.integers(0, 1000, 500), "x": rng.normal(size=500)})
    first = Prep().fit(dates)
    second = Prep().fit(plain)
    assert first.integer_dates == {"c": "%y%m%d%H"} and second.integer_dates == {}
    assert second.feature_names == ["c", "x"] and Prep.integer_dates == {}


def _codes(n=600, seed=0):
    rng = np.random.default_rng(seed)
    return pd.DataFrame(
        {
            "account": rng.choice(rng.integers(0, 300_000, 80), n),  # labels in a wide range
            "age": rng.integers(18, 90, n),
            "price": rng.normal(100, 20, n).round(2),
        }
    )


def _code_position(prep, column="account"):
    return f"f{prep.feature_names.index(f'{column}__code')}"


def test_columns_a_group_reads_as_codes_are_read_as_categories_beside_the_number():
    X = _codes()
    prep = Prep().fit(X, [CodeLevels(["account", "price", "missing"])])
    assert prep.codes == ("account",)  # not the price (decimals) nor the missing column
    assert prep.kind_of("account") == "numeric"  # still a number
    assert prep.feature_names.index("account") == 0
    share = prep.tree(X)[_code_position(prep)]
    assert share.between(0, 1).all() and share.nunique() > 1
    text = prep.catboost(X)[_code_position(prep)]
    assert text.dtype == object and text.iloc[0] == str(X["account"].iloc[0])  # "5", not "5.0"
    assert prep.levels(X)["f0_l"].iloc[0] == str(X["account"].iloc[0])
    assert prep.level_width >= X["account"].nunique()
    assert LinearWide.applies(prep, X)


def test_no_column_is_a_code_without_a_group_that_says_so():
    prep = Prep().fit(_codes())
    assert prep.codes == ()
    assert not [n for n in prep.feature_names if n.endswith("__code")]
    assert not LinearWide.applies(prep, None)


def test_a_code_not_seen_in_training_gets_the_share_of_the_rarest_one():
    X = _codes()
    prep = Prep().fit(X, [CodeLevels(["account"])])
    new = X.head(3).assign(account=[-1, 123456789, np.nan])
    shares = prep.tree(new)[_code_position(prep)]
    rarest = min(prep._code_shares["account"].values())
    assert shares.iloc[0] == shares.iloc[1] == rarest


def test_trend_column_loses_only_the_features_that_grow_when_another_input_moves_with_time():
    days = pd.date_range("2020-01-01", periods=60)
    X = pd.DataFrame(
        {
            "when": days.strftime("%Y-%m-%d"),
            "n": np.arange(60),
            "m": np.arange(60) * 2 + 5,
            "v": np.arange(60) % 7,
        }
    )
    dated = Prep().fit(X, trend="when")
    assert dated.trend_column == "when" and set(dated.trend_carriers) == {"n", "m"}
    assert [f for f in dated.feature_names if f.startswith("when")] == [
        "when__month",
        "when__day",
        "when__dayofweek",
        "when__dayofyear",
        "when__week",
    ]
    counted = Prep().fit(X, trend="n")
    assert "n" not in counted.columns and "when__ordinal" in counted.feature_names
    later = X.assign(when=pd.date_range("2024-03-01", periods=60).strftime("%Y-%m-%d"))
    assert dated.tree(later).shape[1] == dated.tree(X).shape[1]
    assert counted.tree(X.drop(columns="n")).shape == counted.tree(X).shape  # not needed to predict


def test_trend_column_is_read_as_before_when_no_other_input_moves_with_time():
    days = pd.date_range("2020-01-01", periods=60)
    X = pd.DataFrame(
        {"when": days.strftime("%Y-%m-%d"), "n": np.arange(60), "v": np.arange(60) % 7}
    )
    alone = Prep().fit(X.drop(columns="n"), trend="when")  # the date is the only trend there is
    assert alone.trend_column is None and "when__ordinal" in alone.feature_names
    counter = Prep().fit(X.drop(columns="when"), trend="n")
    assert counter.trend_column is None and "n" in counter.columns


def test_a_prep_fitted_before_the_unix_seconds_were_left_out_keeps_its_view():
    year = _unix("2016-01-01", 300)
    prep = Prep().fit(year)
    old = pickle.loads(pickle.dumps(prep))
    old._no_trend = ()  # what a model saved before the rule has
    old._scale = {**old._scale, "f0": (0.0, 1.0)}
    assert _raw_in_linear_view(old, year) and not _raw_in_linear_view(prep, year)
    loaded = pickle.loads(pickle.dumps(prep))  # a model saved now predicts later years alike
    later = _unix("2018-01-01", 200, seed=1)
    assert list(loaded.linear(later).columns) == list(prep.linear(year).columns)


@pytest.mark.parametrize("family", ["LinearBoost", "Linear"])
def test_a_linear_family_fitted_in_one_year_predicts_a_later_year_like_the_mean(family):
    from fione.engine.automl import AutoML
    from fione.engine.config import TrainConfig

    def table(start, seed):
        frame = _unix(start, 300, seed=seed)
        month = pd.to_datetime(frame["when"], unit="s").dt.month.to_numpy()
        frame["y"] = (
            3.0
            + 0.4 * np.sin(month * np.pi / 6)
            + np.random.default_rng(seed).normal(0, 0.3, len(frame))
        )
        return frame

    train, ahead = table("2016-01-01", 0), table("2018-01-01", 1)
    model = AutoML(
        TrainConfig(target="y", max_runtime_secs=60, max_models=3, feature_engineering=False),
        lambda event: None,
        families=[family],
    ).fit(train)
    rmse = float(
        np.sqrt(np.mean((np.asarray(model.predict(ahead.drop(columns="y"))) - ahead["y"]) ** 2))
    )
    assert rmse < 0.6  # a mean of 3.0 and noise of 0.3: the seconds would put it far outside


def test_a_list_nested_too_deep_is_no_list_value_and_no_error():
    values = [str([i, i + 1]) for i in range(40)] + ["[" * 100_000]
    assert number_list_shape(pd.Series(values)) == (1, 0)  # 1 of 41 is not a list


def test_the_rate_of_a_value_a_model_reads_as_the_value_is_left_out_of_that_models_view():
    from fione.engine.features import TextValueEncoding

    rng = np.random.default_rng(0)
    shops = rng.integers(0, 300, 6000).astype(str)
    X = pd.DataFrame({"shop": shops, "x": rng.normal(size=6000)})
    y = (rng.random(6000) < 0.1 + 0.5 * (shops.astype(int) % 2)).astype(int)
    prep = Prep().fit(X, [TextValueEncoding(["shop"])], y)
    rate = [i for i, n in enumerate(prep.feature_names) if n == "shop__text_target"]
    assert len(rate) == 1 and prep._native_at  # the shop is read as text by CatBoost
    at = f"f{rate[0]}"
    tree, catboost = prep.tree(X), prep.catboost(X)
    assert tree.shape[1] == catboost.shape[1] == len(prep.feature_names)  # no column moves
    assert tree[at].nunique() > 1  # the trees keep the rate
    assert (catboost[at] == 0.0).all()  # CatBoost reads the shop itself: a constant in its place
    # a Prep fitted before the views held rates constant has none to hold
    old = Prep().fit(X, [TextValueEncoding(["shop"])], y)
    old._rates_off_catboost = old._rates_off_levels = ()
    assert old.catboost(X)[at].nunique() > 1


def test_a_model_that_reads_the_value_itself_learns_nothing_from_the_rate_of_random_targets():
    import catboost as cb
    from sklearn.metrics import roc_auc_score

    from fione.engine.features import TextValueEncoding
    from fione.engine.search import make_folds

    rng = np.random.default_rng(0)
    shops = np.concatenate(
        [np.full(int(c), f"v{i}") for i, c in enumerate(rng.integers(2, 41, 2000))]
    )
    shops = rng.permutation(shops)[:20000]
    X = pd.DataFrame({"shop": shops, "x": rng.normal(size=len(shops))})
    y = rng.integers(0, 2, len(shops))  # the target tells nothing of the shop
    view = Prep().fit(X, [TextValueEncoding(["shop"])], y).catboost(X)
    cats = [i for i, t in enumerate(view.dtypes) if t is np.dtype(object)]
    oof = np.empty(len(y))
    for a, b in make_folds(y, "classification", 5, 0):
        model = cb.CatBoostClassifier(
            iterations=200,
            learning_rate=0.1,
            depth=6,
            verbose=0,
            random_seed=0,
            thread_count=4,
            allow_writing_files=False,
        )
        oof[b] = model.fit(view.iloc[a], y[a], cat_features=cats).predict_proba(view.iloc[b])[:, 1]
    assert roc_auc_score(y, oof) < 0.55  # a rate read out of the fold sums scored 0.80


def _unfamiliar_frame(n: int = 100) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    return pd.DataFrame(
        {
            "size": np.linspace(0.0, 10.0, n),
            "colour": rng.choice(["red", "green"], n),
            "name": [f"item {i}" for i in range(n)],  # every value different: no set of values
        }
    )


def test_unfamiliar_marks_unseen_values_and_numbers_beyond_the_training_range():
    prep = Prep().fit(_unfamiliar_frame())
    df = pd.DataFrame(
        {
            "size": [5.0, 10.5, -1.0, None, "x"],
            "colour": ["red", "blue", None, "green", "RED"],
            "name": ["new"] * 5,
        }
    )
    found = {(column, problem): rows.tolist() for column, problem, rows in prep.unfamiliar(df)}
    assert found == {
        ("colour", "unseen_value"): [False, True, False, False, True],
        ("size", "outside_range"): [False, True, True, False, False],
    }


def test_unfamiliar_is_empty_for_rows_like_the_training_rows():
    frame = _unfamiliar_frame()
    assert Prep().fit(frame).unfamiliar(frame) == []


def test_unfamiliar_checks_only_numbers_for_a_model_that_kept_no_repeating_columns():
    prep = Prep().fit(_unfamiliar_frame())
    del prep.repeating  # as a model pickled without it: which values repeat is not known
    df = pd.DataFrame({"size": [99.0], "colour": ["blue"], "name": ["new"]})
    assert [(c, p) for c, p, _ in prep.unfamiliar(df)] == [("size", "outside_range")]


def test_unfamiliar_takes_a_number_too_large_to_read_as_missing():
    prep = Prep().fit(_unfamiliar_frame())
    df = pd.DataFrame({"size": ["1e999", "-inf"], "colour": ["red", "red"], "name": ["a", "b"]})
    assert prep.unfamiliar(df) == []


def test_unfamiliar_leaves_out_free_text_even_when_its_sentences_repeat():
    rng = np.random.default_rng(0)
    words = "the delivery was late and the box arrived damaged but support helped quickly".split()
    sentences = [" ".join(rng.choice(words, 12)) for _ in range(60)]
    frame = _unfamiliar_frame(300).assign(review=rng.choice(sentences, 300))
    prep = Prep().fit(frame)
    assert "review" in prep.prose
    assert "review" not in prep.repeating and "colour" in prep.repeating


def test_outside_takes_a_number_too_large_to_read_as_missing():
    prep = Prep().fit(_unfamiliar_frame())
    df = pd.DataFrame({"size": ["1e999"] * 5 + ["5"] * 15, "colour": "red", "name": "a"})
    assert prep.outside(df) == []
