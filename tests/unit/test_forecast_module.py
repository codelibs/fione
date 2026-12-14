"""The rows of a forecast several periods ahead (``forecast_rows``)."""

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from fione.modules import registry
from fione.modules.registry import ModuleContext, ModuleError, get_builtin, validate_output
from fione.schema import validate_args

FEATURES = ["y_last1", "y_last2", "y_last3", "y_mean3", "y_mean7", "y_season7"]


def run(df, **params):
    """Run the module the way the handler does: validated params, checked output."""
    module = get_builtin("forecast_rows")
    params = {"time": "date", "target": "y", "horizon": 3, "lags": 3, **params}
    out = module.run(df.copy(), validate_args(module.params, params), ModuleContext())
    return validate_output(out.df), out.notes


def daily(values, start="2024-01-01", **columns) -> pd.DataFrame:
    dates = pd.date_range(start, periods=len(values), freq="D")
    return pd.DataFrame({"date": dates, "y": values, **columns})


def dated(dates, values=None) -> pd.DataFrame:
    return pd.DataFrame({"date": dates, "y": values or list(range(len(dates)))})


def two_series(n=40) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    frames = [daily(rng.normal(size=n).round(3), shop=[shop] * n) for shop in ("a", "b")]
    return pd.concat(frames, ignore_index=True)


def day(text: str) -> dt.date:
    return dt.date.fromisoformat(text)


def with_origin(out: pd.DataFrame) -> pd.DataFrame:
    """The rows of a daily table with the date of their origin."""
    steps = pd.to_timedelta(out["steps_ahead"], unit="D")
    return out.assign(origin=pd.to_datetime(out["date"]) - steps)


def test_one_row_per_origin_and_step():
    out, _ = run(daily([float(v) for v in range(1, 11)], extra=list("abcdefghij")))
    assert list(out.columns) == ["date", "steps_ahead", *FEATURES, "y"]  # "extra" is left out
    # origins are days 3 to 9 (3 values of history; the last day has nothing after it)
    assert len(out) == 3 * 5 + 2 + 1
    row = out.iloc[1].to_dict()  # origin 3 January (value 3), two days ahead
    assert row["date"] == day("2024-01-05") and row["steps_ahead"] == 2 and row["y"] == 5
    assert (row["y_last1"], row["y_last2"], row["y_last3"]) == (3, 2, 1)
    assert row["y_mean3"] == 2 and row["y_mean7"] == 2
    assert np.isnan(row["y_season7"])  # 29 December is before the series
    assert (out["y"] == out["y_last1"] + out["steps_ahead"]).all()


def test_the_season_value_is_the_latest_one_known_at_the_origin():
    out, _ = run(daily([float(v) for v in range(1, 31)]), horizon=10)
    seen = out.dropna(subset=["y_season7"])
    # a whole number of weeks before the date forecast, and no later than the origin
    back = seen["y"] - seen["y_season7"]
    assert (back == 7 * np.ceil(seen["steps_ahead"] / 7)).all()
    assert (seen["y_season7"] <= seen["y_last1"]).all()
    assert set(seen["steps_ahead"]) == set(range(1, 11))


@pytest.mark.parametrize("cut", ["2024-01-12", "2024-01-25"])
def test_no_value_after_the_origin_reaches_a_feature(cut):
    full = two_series()
    changed = full.copy()
    after = changed["date"] > cut
    changed.loc[after, "y"] = changed.loc[after, "y"] * -7 + 1000
    more = daily([5e6] * 10, start="2024-02-10", shop=["a"] * 10)
    changed = pd.concat([changed, more], ignore_index=True)
    before, _ = run(full, by=["shop"], horizon=9)
    later, _ = run(changed, by=["shop"], horizon=9)
    before, later = with_origin(before), with_origin(later)
    known = ["shop", "origin", "steps_ahead", "date", *FEATURES]
    a = before[before["origin"] <= cut][known].reset_index(drop=True)
    b = later[later["origin"] <= cut][known].reset_index(drop=True)
    assert len(a)
    pd.testing.assert_frame_equal(a, b)


def test_forecast_rows_are_the_train_rows_of_the_last_origin():
    full = two_series()
    cut = "2024-01-25"
    train, _ = run(full, by=["shop"], horizon=5)
    ahead, _ = run(full[full["date"] <= cut], by=["shop"], horizon=5, mode="forecast")
    assert list(ahead.columns) == [c for c in train.columns if c != "y"]
    assert len(ahead) == 2 * 5
    assert ahead["date"].min() == day("2024-01-26")
    assert ahead["date"].max() == day("2024-01-30")
    train = with_origin(train)
    same = train[train["origin"] == cut][ahead.columns].reset_index(drop=True)
    pd.testing.assert_frame_equal(same, ahead)


def test_each_series_is_forecast_from_its_own_last_value():
    frame = two_series()
    frame = frame[(frame["shop"] == "a") | (frame["date"] <= "2024-01-31")]
    out, notes = run(frame, by=["shop"], mode="forecast")
    assert out.groupby("shop")["date"].min().to_dict() == {
        "a": day("2024-02-10"),
        "b": day("2024-02-01"),
    }
    assert [n["kind"] for n in notes] == ["forecast_rows", "forecast_behind"]


def test_rows_at_the_end_without_a_value_are_the_periods_to_forecast():
    out, _ = run(daily([1.0, 2.0, 3.0, 4.0, np.nan, np.nan]), mode="forecast")
    assert out["date"].tolist() == [day(f"2024-01-0{d}") for d in (5, 6, 7)]
    assert out["y_last1"].tolist() == [4.0] * 3


def test_a_missing_period_is_empty_not_the_one_before():
    frame = daily([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0])
    frame.loc[5, "y"] = np.nan  # 6 January: an empty value
    frame = frame.drop(index=4)  # 5 January: no row
    out, notes = run(frame, horizon=2)
    out = with_origin(out)
    assert not out["date"].isin([day("2024-01-05"), day("2024-01-06")]).any()  # no target
    assert not out["origin"].isin(["2024-01-05", "2024-01-06"]).any()
    row = out[(out["origin"] == "2024-01-07") & (out["steps_ahead"] == 1)].iloc[0]
    assert row["y_last1"] == 7 and np.isnan(row["y_last2"]) and np.isnan(row["y_last3"])
    assert row["y_mean3"] == 7  # of the values there are
    gaps = [n for n in notes if n["kind"] == "forecast_gaps"]
    assert gaps[0]["message"].startswith("2 periods")


@pytest.mark.parametrize(
    "dates, expected",
    [
        (["2023-10-31", "2023-11-30", "2023-12-31"], ["2024-01-31", "2024-02-29", "2024-03-31"]),
        (["2024-10-01", "2024-11-01", "2024-12-01"], ["2025-01-01", "2025-02-01", "2025-03-01"]),
        (["2023-10-30", "2023-11-30", "2023-12-30"], ["2024-01-30", "2024-02-29", "2024-03-30"]),
        (["2023-07-01", "2023-10-01", "2024-01-01"], ["2024-04-01", "2024-07-01", "2024-10-01"]),
        (["2024-01-01", "2024-01-08", "2024-01-15"], ["2024-01-22", "2024-01-29", "2024-02-05"]),
    ],
    ids=["month ends", "first of the month", "30th", "quarters", "weeks"],
)
def test_future_dates_follow_the_spacing(dates, expected):
    out, _ = run(dated(dates), mode="forecast")
    assert out["date"].tolist() == [day(d) for d in expected]


def test_the_season_follows_the_spacing():
    months = pd.date_range("2020-01-01", periods=30, freq="MS").strftime("%Y-%m-%d")
    out, _ = run(dated(months.tolist()))
    assert "y_season12" in out.columns
    out, _ = run(dated(months.tolist()), season=1)
    assert not [c for c in out.columns if "season" in c]


@pytest.mark.parametrize(
    "frame, params, message",
    [
        (dated(["2024-01-01", "2024-01-01", "2024-01-02"]), {}, "more than one row dated"),
        (dated(["2024-01-01"]), {}, "no series has two dates"),
        (dated(["2024-01-01", "2024-01-08", "2024-01-14"]), {}, "cannot be told"),
        (dated(["2024-01-01", "2024-02-01", "2024-03-02"]), {}, "cannot be told"),
        (dated(["2024-01-01 10:00", "2024-01-02 10:00"]), {}, "time of day"),
        (dated([1, 2, 3]), {}, "must hold dates"),
        (dated(["2024-01-01", None, "2024-01-03"]), {}, "empty values"),
        (daily(["a", "b", "c"]), {}, "not numeric"),
        (daily([1.0, np.inf, 2.0]), {}, "not finite"),
        (daily([1.0, 2.0, 3.0]), {}, "history"),
        (daily([1.0, 2.0]), {"target": "date"}, "different"),
        (daily([1.0, 2.0]), {"by": ["y"]}, "different"),
    ],
)
def test_refusals(frame, params, message):
    with pytest.raises(ModuleError, match=message):
        run(frame, **params)


def test_the_result_is_refused_over_the_cell_cap_before_it_is_built(monkeypatch):
    monkeypatch.setattr(registry, "MAX_OUTPUT_CELLS", 1000)
    with pytest.raises(ModuleError, match="cells"):  # 40 days x 30 steps
        run(daily([1.0] * 40), horizon=30)
    with pytest.raises(ModuleError, match="cells"):  # the calendar between two far dates
        run(dated(["1900-01-01", "1900-01-02", "2000-01-01"]))


def test_a_whole_number_target_and_series_keys_keep_their_type():
    frame = daily(pd.array([2**53 + 1] * 6, dtype="Int64"), item=pd.array([7] * 6, dtype="Int64"))
    out, _ = run(frame, by=["item"])
    assert str(out["y"].dtype) == "Int64" and str(out["item"].dtype) == "Int64"
    assert (out["y"] == 2**53 + 1).all() and (out["item"] == 7).all()


def test_the_features_of_each_series_are_its_own_earlier_values():
    frame = two_series(20)
    frame.loc[[25, 26], "y"] = np.nan  # a gap in series b
    out, _ = run(frame.sample(frac=1, random_state=0), by=["shop"])  # rows in any order
    value = dict(zip(zip(frame["shop"], frame["date"], strict=True), frame["y"], strict=True))
    for row in with_origin(out).to_dict("records"):
        shop, origin = row["shop"], row["origin"]
        latest = [value.get((shop, origin - pd.Timedelta(days=k)), np.nan) for k in range(7)]
        np.testing.assert_equal([row[f"y_last{k + 1}"] for k in range(3)], latest[:3])
        assert row["y_mean3"] == pytest.approx(np.nanmean(latest[:3]))
        assert row["y_mean7"] == pytest.approx(np.nanmean(latest))
        assert row["y"] == value[shop, pd.Timestamp(row["date"])]


def test_short_and_stopped_series_are_told():
    short = daily([1.0, 2.0], shop=["new"] * 2)
    long = daily([1.0] * 20, shop=["old"] * 20)
    frame = pd.concat([short, long], ignore_index=True)
    out, notes = run(frame, by=["shop"])
    assert set(out["shop"]) == {"old"}
    assert [n["kind"] for n in notes] == ["forecast_train", "forecast_short"]
    out, notes = run(frame, by=["shop"], mode="forecast")
    assert set(out["shop"]) == {"new", "old"}
    assert [n["kind"] for n in notes] == ["forecast_rows", "forecast_short", "forecast_behind"]


def test_a_series_with_many_periods_missing_keeps_them_empty():
    dense = daily([1.0] * 40, shop=["dense"] * 40)
    sparse = daily([1.0] * 40, shop=["sparse"] * 40).iloc[[0, 1, 4, 6, 11, 12, 16]]
    out, notes = run(pd.concat([dense, sparse]), by=["shop"], mode="forecast")
    assert out.groupby("shop")["date"].min()["sparse"] == day("2024-01-18")
    of_sparse = out[out["shop"] == "sparse"].iloc[0]
    assert of_sparse["y_last1"] == 1 and np.isnan(of_sparse["y_last2"])
    assert "forecast_gaps" in [n["kind"] for n in notes]


def test_a_series_of_one_date_is_forecast_and_learns_nothing():
    frame = pd.concat([daily([1.0] * 20, shop=["old"] * 20), daily([5.0], shop=["new"])])
    out, notes = run(frame, by=["shop"])
    assert set(out["shop"]) == {"old"}
    assert "forecast_short" in [n["kind"] for n in notes]
    out, _ = run(frame, by=["shop"], mode="forecast")
    assert out[out["shop"] == "new"]["y_last1"].tolist() == [5.0] * 3


@pytest.mark.parametrize("freq", ["7D", "MS"], ids=["weekly", "monthly"])
def test_a_series_of_another_spacing_is_refused_by_name(freq):
    other = pd.DataFrame(
        {"date": pd.date_range("2024-01-01", periods=6, freq=freq), "y": 1.0, "shop": "other"}
    )
    frame = pd.concat([daily([1.0] * 80, shop=["d"] * 80), other], ignore_index=True)
    with pytest.raises(ModuleError, match="1 series, such as series shop=other"):
        run(frame, by=["shop"])


def test_a_stray_date_does_not_change_the_period_of_a_table():
    dates = pd.date_range("2024-01-01", periods=30, freq="7D").tolist()
    frame = dated([*dates, pd.Timestamp("2024-01-02")])
    with pytest.raises(ModuleError, match="stray"):
        run(frame)


def planned(n=30, future=3) -> pd.DataFrame:
    """A daily history with a price for each day, and for ``future`` days whose value is empty."""
    price = [100 + d for d in range(n + future)]
    return daily([float(v) for v in range(n)] + [np.nan] * future, price=price)


def test_a_known_column_holds_its_value_at_the_date_forecast():
    out, _ = run(planned(), known=["price"])
    assert list(out.columns) == ["date", "steps_ahead", *FEATURES, "price", "y"]
    assert len(out) and (out["price"] == 100 + out["y"]).all()


def test_the_rows_to_forecast_take_known_values_from_the_periods_without_a_target():
    frame = planned()
    ahead, notes = run(frame, known=["price"], mode="forecast")
    assert ahead["date"].tolist() == [day("2024-01-31"), day("2024-02-01"), day("2024-02-02")]
    assert ahead["price"].tolist() == [130, 131, 132]
    assert [n["kind"] for n in notes] == ["forecast_rows"]  # the planned periods are no gaps
    train, _ = run(frame, known=["price"])
    assert str(train["price"].dtype) == str(ahead["price"].dtype) == "Int64"


def test_known_values_that_are_missing_stay_empty_and_are_told():
    frame = planned(future=1).astype({"price": "Int64"})
    ahead, notes = run(frame, known=["price"], mode="forecast")
    assert ahead["price"].tolist() == [130, pd.NA, pd.NA]
    told = [n for n in notes if n["kind"] == "forecast_unknown"]
    assert told[0]["message"].startswith("2 rows")


def test_known_columns_keep_text_and_true_or_false_per_series():
    frames = []
    for shop, offset in (("a", 0), ("b", 1)):
        days = 12
        frames.append(
            daily(
                [1.0] * 10 + [np.nan] * 2,
                shop=[shop] * days,
                promo=[(d + offset) % 2 == 0 for d in range(days)],
                event=[f"{shop}{d}" for d in range(days)],
            )
        )
    ahead, _ = run(
        pd.concat(frames, ignore_index=True),
        by=["shop"],
        known=["promo", "event"],
        horizon=2,
        mode="forecast",
    )
    assert ahead["event"].tolist() == ["a10", "a11", "b10", "b11"]
    assert ahead["promo"].tolist() == [True, False, False, True]


def test_an_attribute_named_in_by_is_on_every_row():
    frame = two_series(20)
    frame["region"] = frame["shop"].map({"a": "north", "b": "south"})
    ahead, _ = run(frame, by=["shop", "region"], mode="forecast")
    pairs = ahead[["shop", "region"]].drop_duplicates().values.tolist()
    assert pairs == [["a", "north"], ["b", "south"]]


@pytest.mark.parametrize(
    "params, message",
    [
        ({"known": ["y"]}, "different"),
        ({"known": ["date"]}, "different"),
        ({"known": ["price"], "by": ["price"]}, "different"),
        ({"known": ["nothing"]}, "unknown column"),
    ],
)
def test_known_columns_are_refused(params, message):
    with pytest.raises(ModuleError, match=message):
        run(planned(), **params)


def test_an_empty_value_in_a_given_period_is_not_told_as_a_missing_row():
    frame = planned()
    frame["holiday"] = None
    frame.loc[31, "holiday"] = "newyear"  # empty on ordinary days
    ahead, notes = run(frame, known=["holiday"], mode="forecast")
    assert ahead["holiday"].notna().tolist() == [False, True, False]
    assert [n["kind"] for n in notes] == ["forecast_rows"]


@pytest.mark.parametrize("name", ["steps_ahead", "y_last1", "y_season7"])
def test_a_known_column_named_like_a_column_of_the_module_is_refused(name):
    with pytest.raises(ModuleError, match="rename it"):
        run(planned().rename(columns={"price": name}), known=[name])
