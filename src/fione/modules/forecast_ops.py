"""The rows of a forecast several periods ahead: ``forecast_rows``.

The table holds one value of each series per period (a day, a week, a month). The module makes one
row per series, origin (the last period the forecast knows) and step ahead: what is known at the
origin, the step and the date of the period forecast. With ``mode`` train the row also holds the
value of that period, so one model learns every step; with ``mode`` forecast the rows are those of
the last origin of each series, to predict. Both come from the same rows, and no value after the
origin reaches any of them. The columns named in ``known`` (a price, a holiday) are the
exception: their values are settled beforehand, and a row holds those of the date forecast.
"""

import numpy as np
import pandas as pd

from fione.modules import registry
from fione.modules.registry import (
    Module,
    ModuleError,
    ModuleOutput,
    pick_columns,
    read_dates,
    register,
    require_column,
)
from fione.projects.ingest import unique_names

STEPS = "steps_ahead"
# Periods of a year (or of a week) for the spacings that have one, as (unit, step).
_SEASONS = {("day", 1): 7, ("day", 7): 52, ("month", 1): 12, ("month", 2): 6, ("month", 3): 4}


def _series_name(df: pd.DataFrame, by: list[str], row: int) -> str:
    if not by:
        return "the data"
    return "series " + ", ".join(f"{c}={df[c].iloc[row]}" for c in by)


def _month_days(months: np.ndarray) -> np.ndarray:
    """The number of days of each month, given as months since 1970-01."""
    start = months.astype("datetime64[M]")
    after = start + np.timedelta64(1, "M")
    return (after.astype("datetime64[D]") - start.astype("datetime64[D]")).astype(np.int64)


def _check_size(rows: int, columns: int) -> None:
    """``ModuleError`` if ``rows`` x ``columns`` are over the cell cap, before they are built."""
    if rows * columns > registry.MAX_OUTPUT_CELLS:
        raise ModuleError(
            f"{rows:,} rows of {columns} columns are needed; at most "
            f"{registry.MAX_OUTPUT_CELLS:,} cells are allowed. Use a shorter horizon or history, "
            "or fewer lags"
        )


def _spacing(df, by, time, codes, days, rows) -> tuple[str, int, np.ndarray, np.ndarray]:
    """``(unit, step, numbers, anchors)`` of the dates of all series, sorted by series and date:
    ``numbers`` counts each date in ``unit`` (days or calendar months), ``step`` is the units of
    one period and ``anchors`` the day of the month of each series of months. ``ModuleError``
    when a date repeats within a series or the spacing cannot be told."""

    def named(at: int) -> str:
        return _series_name(df, by, rows[at])

    same = codes[1:] == codes[:-1]
    repeated = np.flatnonzero(same & (days[1:] == days[:-1]))
    if len(repeated):
        at = repeated[0]
        date = days[at].astype("datetime64[D]")
        raise ModuleError(
            f"{named(at)} has more than one row dated {date}; keep one row per date (Summarize "
            "rows by key does this), or name the columns that identify a series in 'by'"
        )
    if not same.any():
        raise ModuleError("the spacing of the dates cannot be told: no series has two dates")
    counts = np.bincount(codes)
    months = days.astype("datetime64[D]").astype("datetime64[M]").astype(np.int64)
    day = days - months.astype("datetime64[M]").astype("datetime64[D]").astype(np.int64) + 1
    length = _month_days(months)
    starts = np.r_[0, np.cumsum(counts)[:-1]]
    # dates that are all month ends stay month ends; else one day of the month (or the last)
    ends = np.minimum.reduceat((day == length).astype(np.int8), starts)
    anchors = np.where(ends == 1, 31, np.maximum.reduceat(day, starts))
    if (day == np.minimum(anchors[codes], length)).all():
        unit, numbers = "month", months
    else:
        unit, numbers = "day", days
    gaps = (numbers[1:] - numbers[:-1])[same]
    series = codes[1:][same]
    step = int(gaps.min())
    smallest = f"{step} {unit}{'s' if step > 1 else ''}"
    short = int((gaps == step).sum())
    if short * 10 < len(gaps):  # a stray date would make every other step a gap
        raise ModuleError(
            f"the spacing of the dates in '{time}' cannot be told: the smallest step, {smallest}, "
            f"is that of only {short:,} of {len(gaps):,} steps (one is in "
            f"{named(np.flatnonzero(same)[np.argmin(gaps)])}). Check for a stray date"
        )
    closest = np.full(len(counts), np.iinfo(np.int64).max)
    np.minimum.at(closest, series, gaps)
    off = (counts > 1) & (closest != step)  # a series of one date has no step to judge
    off[series[gaps % step != 0]] = True
    if off.any():
        at = np.flatnonzero(off[codes])[0]
        raise ModuleError(
            f"the spacing of the dates in '{time}' cannot be told for {int(off.sum()):,} series, "
            f"such as {named(at)}: the smallest step is {smallest}, and a series needs two dates "
            "that close and no date off that step. Dates must be daily, weekly, monthly or "
            "otherwise evenly spaced, the same in every series; check those dates, or leave such "
            "series out (with Slice rows)"
        )
    return unit, step, numbers, anchors


def _at_rows(column: pd.Series, rows: np.ndarray) -> pd.Series:
    """The values of ``column`` at input ``rows``, empty where a row is -1."""
    values = column.reset_index(drop=True)
    if values.dtype.kind == "b":  # keep the type where a value is missing
        values = values.astype("boolean")
    elif values.dtype.kind in "iu":
        values = values.astype("Int64" if values.dtype.kind == "i" else "UInt64")
    return values.reindex(rows).reset_index(drop=True)


def forecast_rows(df, params, ctx):
    time, target = require_column(df, params["time"]), require_column(df, params["target"])
    by = pick_columns(df, params["by"]) if params["by"] else []
    settled = pick_columns(df, params["known"]) if params["known"] else []
    if len({time, target, *by, *settled}) != len(by) + len(settled) + 2:
        raise ModuleError("time, target, the by and the known columns must all be different")
    values = df[target]
    if not pd.api.types.is_numeric_dtype(values) or pd.api.types.is_bool_dtype(values):
        raise ModuleError(f"column '{target}' is not numeric")
    values = values.to_numpy(dtype=float, na_value=np.nan)
    if np.isinf(values).any():
        raise ModuleError(f"column '{target}' has values that are not finite")
    if not len(df):
        raise ModuleError("the dataset has no rows")
    stamps = read_dates(df[time], f"time column '{time}'")
    if stamps.isna().any():
        raise ModuleError(f"time column '{time}' has empty values; remove those rows first")
    if (stamps != stamps.dt.normalize()).any():
        raise ModuleError(f"time column '{time}' has a time of day; it must hold whole days")
    days = stamps.to_numpy().astype("datetime64[D]").astype(np.int64)
    codes = df.groupby(by, dropna=False).ngroup().to_numpy() if by else np.zeros(len(df), np.int64)

    rows = np.lexsort((days, codes))  # the input rows by series and date
    codes, days, values = codes[rows], days[rows], values[rows]
    unit, step, numbers, anchors = _spacing(df, by, time, codes, days, rows)

    # Each series on its own regular calendar: a period with no row stays empty.
    first = np.flatnonzero(np.r_[True, codes[1:] != codes[:-1]])  # sorted rows, by series
    last = np.r_[first[1:], len(codes)] - 1
    periods = (numbers[last] - numbers[first]) // step + 1
    horizon, lags, mode = params["horizon"], params["lags"], params["mode"]
    season = params["season"] or _SEASONS.get((unit, step), 0)
    windows = sorted({w for w in (lags, season) if w > 1})
    names = [*by, time, STEPS]
    names += [f"{target}_last{k}" for k in range(1, lags + 1)]
    names += [f"{target}_mean{w}" for w in windows]
    names += [f"{target}_season{season}"] if season > 1 else []
    for column in settled:  # a renamed column would not be the one "known" names
        if column in names[len(by) :]:
            raise ModuleError(
                f"the known column '{column}' has the name of a column this module makes; "
                "rename it (Rename columns does this)"
            )
    names += settled
    names += [target] if mode == "train" else []
    total = int(periods.sum())
    _check_size(total, len(names))
    begin = np.r_[0, np.cumsum(periods)[:-1]]  # where each series starts on the grid
    places = begin[codes] + (numbers - numbers[first][codes]) // step
    grid = np.full(total, np.nan)
    grid[places] = values
    row_at = np.full(total, -1, dtype=np.int64)  # the input row of each place, -1 without one
    row_at[places] = rows
    series = np.repeat(np.arange(len(first)), periods)
    start, end = begin[series], (begin + periods)[series]
    observed = ~np.isnan(grid)
    seen = np.add.reduceat(observed.astype(np.int64), begin)
    if (seen == 0).any():
        name = _series_name(df, by, rows[first[np.argmin(seen)]])
        raise ModuleError(f"{name} has no value in '{target}'")

    latest = np.maximum.reduceat(np.where(observed, np.arange(total), -1), begin)
    if mode == "train":
        origins = np.flatnonzero(observed & (np.arange(total) - start >= lags - 1))
        before = np.r_[0, np.cumsum(observed)]  # values before each place of the grid
        reach = np.minimum(origins + horizon + 1, end[origins])
        made = int((before[reach] - before[origins + 1]).sum())
        if not made:
            raise ModuleError(
                f"no series has a value after {lags} periods of history; lower 'lags' or give a "
                "longer history"
            )
        _check_size(made, len(names))
        found = []
        for h in range(1, horizon + 1):
            at = origins[origins + h < end[origins]]
            at = at[observed[at + h]]
            found.append((at, np.full(len(at), h)))
        origin, ahead = (np.concatenate(part) for part in zip(*found, strict=True))
        order = np.lexsort((ahead, origin))
        origin, ahead = origin[order], ahead[order]
    else:
        _check_size(len(first) * horizon, len(names))
        origin = np.repeat(latest, horizon)
        ahead = np.tile(np.arange(1, horizon + 1), len(first))

    of = series[origin]
    dates = numbers[first][of] + (origin - begin[of] + ahead) * step
    if unit == "month":
        day = np.minimum(anchors[of], _month_days(dates))
        dates = dates.astype("datetime64[M]").astype("datetime64[D]").astype(np.int64) + day - 1

    def known(at: np.ndarray) -> np.ndarray:
        """The values at grid places ``at``, empty before the start of the series."""
        inside = at >= start[origin]
        return np.where(inside, grid[np.where(inside, at, 0)], np.nan)

    columns = [df[c].iloc[rows[first][of]].reset_index(drop=True) for c in by]
    columns.append(pd.Series(dates.astype("datetime64[D]").astype(object)))
    columns.append(pd.Series(ahead, dtype="int64"))
    columns += [pd.Series(known(origin - k)) for k in range(lags)]
    for window in windows:
        rolled = pd.Series(grid).groupby(series).rolling(window, min_periods=1).mean()
        columns.append(pd.Series(rolled.to_numpy()[origin]))
    if season > 1:
        # the latest value at or before the origin that is whole seasons before the date
        back = (ahead + season - 1) // season * season
        columns.append(pd.Series(known(origin + ahead - back)))
    absent = 0  # rows to make whose period has no input row to take the known values from
    if settled:
        place = origin + ahead  # past the last date of the series there is no row
        held = np.where(place < end[origin], row_at[np.minimum(place, total - 1)], -1)
        for column in settled:
            columns.append(_at_rows(df[column], held))
        absent = int((held < 0).sum())
    if mode == "train":
        columns.append(df[target].iloc[row_at[origin + ahead]].reset_index(drop=True))
    out = pd.concat(columns, axis=1).set_axis(unique_names(names), axis=1)
    notes = [_advice(mode, len(out), len(first), time, target)]
    # periods after the last value of a series are those to forecast, not gaps
    empty = int((latest - begin + 1).sum() - observed.sum())
    if empty:
        notes.append(
            _note(
                "forecast_gaps",
                f"{empty:,} periods between the first and the last date of a series have no "
                f"value of '{target}' (no row, or an empty value): they stay empty, and are not "
                "filled or skipped over",
            )
        )
    if mode == "train":
        short, effect = len(first) - len(np.unique(series[origin])), "add no rows"
    else:
        short = int((latest - begin + 1 < lags).sum())
        effect = "are forecast with some values empty"
    if short:
        notes.append(
            _note(
                "forecast_short",
                f"{short:,} series have too short a history for {lags} values (lags), and {effect}",
            )
        )
    if mode == "forecast" and absent:
        notes.append(
            _note(
                "forecast_unknown",
                f"{absent:,} rows to predict have no values of the 'known' columns: give a row "
                "dated in each period forecast, with an empty target and those values",
            )
        )
    if mode == "forecast":
        ends = (numbers[first] + (latest - begin) * step).astype(np.int64)
        behind = int((ends <= ends.max() - step).sum())  # by a period or more
        if behind:
            notes.append(
                _note(
                    "forecast_behind",
                    f"{behind:,} series have their last value before the latest one: their "
                    "forecast starts after their own last value",
                )
            )
    return ModuleOutput(out, notes=tuple(notes))


def _note(kind: str, message: str) -> dict:
    return {"message": message, "kind": kind}


def _advice(mode: str, rows: int, series: int, time: str, target: str) -> dict:
    """What to do with the rows, which the job shows."""
    if mode == "train":
        return _note(
            "forecast_train",
            f"{rows:,} rows to learn from, of {series:,} series. Train a model of '{target}' on "
            f"them with time_column '{time}', so that later dates are validated on earlier ones: "
            "the value of one date is in several rows, and validation on shuffled rows would "
            "score far too well. Then run this module with mode forecast and the same settings, "
            "and predict those rows",
        )
    return _note(
        "forecast_rows",
        f"{rows:,} rows to predict, of {series:,} series. Predict them with a model trained on "
        "the rows of mode train made with the same settings",
    )


_NAME = {"type": "string", "maxLength": 1000, "column_of": "dataset"}

register(
    Module(
        "forecast_rows",
        "Rows to forecast several periods ahead",
        "frame",
        {
            "type": "object",
            "properties": {
                "time": {**_NAME, "description": "the column of dates, one row per period"},
                "target": {**_NAME, "description": "the number to forecast"},
                "by": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 20,
                    "default": [],
                    "column_of": "dataset",
                    "description": "the columns that identify a series, such as shop and item",
                },
                "known": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 50,
                    "default": [],
                    "column_of": "dataset",
                    "description": (
                        "columns whose value for a date is settled before it, such as a price or"
                        " a holiday: each row holds the value at the date forecast (mode forecast"
                        " reads it from rows of the coming periods with an empty target)"
                    ),
                },
                "horizon": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "how many periods ahead to forecast",
                },
                "mode": {
                    "type": "string",
                    "enum": ["train", "forecast"],
                    "default": "train",
                    "description": (
                        "train: rows to learn from (train on them with time_column set to the"
                        " date column, or the score is far too good); forecast: the rows of the"
                        " coming periods, to predict (with the same other settings)"
                    ),
                },
                "lags": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 7,
                    "description": "how many of the latest values each row holds",
                },
                "season": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 1000,
                    "default": 0,
                    "description": (
                        "periods in one cycle; 0: 7 for daily, 52 for weekly, 12 for monthly,"
                        " 6 for two-monthly, 4 for quarterly dates; 1: none"
                    ),
                },
            },
            "required": ["time", "target", "horizon"],
        },
        forecast_rows,
    )
)
