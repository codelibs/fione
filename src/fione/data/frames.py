import re
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

import numpy as np
import pandas as pd
from pandas.tseries.api import guess_datetime_format

ColumnType = Literal["numeric", "categorical", "text", "datetime"]

_JAPANESE_DATE = re.compile(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日?")
# A date with a month name and a time joined by a colon, as SAS writes a datetime
# (29JAN14:00:00:00, 01FEB2014:21:16): the colon is read as the space between them.
_COLON_BEFORE_TIME = re.compile(
    r"^\s*(\d{1,2}[A-Za-z]{3}(?:\d{4}|\d{2})):(\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*$"
)
_YEAR_FIRST = re.compile(r"^\s*\d{4}\D")
_DAY_MONTH = re.compile(r"^\s*(\d{1,2})[-/.](\d{1,2})[-/.]\d{2,4}")
_TWO_DIGIT_DATE = re.compile(r"^\s*\d{1,2}[/.-]\d{1,2}[/.-]\d{2}(?![\d/.-])")
_SAMPLE = 1000
_MIN_PARSED = 0.95
_MIN_VALUES = 5
_MIN_SIGNAL = 0.5
_PLAIN_NUMBER = r"^\s*(?:[-+]?\d+(?:\.\d+)?|\d+/\d+)\s*$"
_YEAR_SIGNAL = r"(?<!\d)(?:19|20)\d{2}(?!\d)|\d{4}年"
# A date with the year in two digits (2/20/15), and one of them with a field above 12 (a day):
# a column of such dates has the signal of a year only when many values have a day above 12, which
# scores and ratios (3-1-20) do not have.
_TWO_DIGIT_YEAR = r"(?<![\d/.-])\d{1,2}[/.-]\d{1,2}[/.-]\d{2}(?![\d:/.-])"
_WIDE_FIELD = (
    r"(?<![\d/.-])(?:(?:1[3-9]|2\d|3[01])[/.-]\d{1,2}|\d{1,2}[/.-](?:1[3-9]|2\d|3[01]))"
    r"[/.-]\d{2}(?![\d:/.-])"
)
_MIN_SPREAD = 0.25
# A longer cell is no date. The patterns here and the date parser take far longer than the length
# of a cell: a long run of digits would hold the web process for hours.
_MAX_DATE_CHARS = 100
_DATE_SIGNAL = (
    _YEAR_SIGNAL + r"|(?i:\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b)"
    r"|\d+月"
    r"|\d{1,2}:\d{2}:\d{2}"
)


# A column name that reads as a time: date, time, day, week, month, year, period, step, tick or
# epoch as a word of its own (date_id, DayIdx, week_no, years), or its Japanese counterpart.
_TIME_NAME = re.compile(
    r"(?i:(?<![a-z])(?:date|time|day|week|month|year|period|step|tick|epoch)s?(?![a-z]))"
    r"|日付|日数|日目|週|時刻|期間|年月"
)


def is_time_name(name: str) -> bool:
    """Whether ``name`` reads as a time."""
    return bool(_TIME_NAME.search(re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name)))


# A time word with a counter's suffix (date_id, DayIdx, week_no): the column numbers the days or
# periods, where a bare time word may be a calendar field or a duration (day, DAYS_BIRTH, Year).
_TIME_INDEX_NAME = re.compile(
    r"(?i:(?<![a-z])(?:date|time|day|week|month|year|period|step|tick|epoch)[_ -]?"
    r"(?:id|idx|index|no|num|number)(?![a-z]))"
)

# A counter runs through consecutive numbers: its first to its last value span at most this many
# times its different values, which a measure of time (a duration, a number of days) seldom does.
COUNTER_SPREAD = 1.5
# An id in a column name: "id" as a word or the end of one (user_id, TransactionID), or an id fused
# to the initial of what it numbers (iid, pid, uid, cid, sid, oid, gid, tid), as the whole name;
# other letters give words (kid, bid, mid, aid).
ID_WORD = re.compile(
    r"(?<![A-Za-z])(?:id|ID|Id)(?![a-z])|[a-z0-9](?:Id|ID)(?![a-z])"
    r"|(?<![A-Za-z])(?:[ipucsogt]id|[IPUCSOGT]ID|[IPUCSOGT]id)(?![a-z])|番号"
)


def is_counter_name(name: str) -> bool:
    """Whether ``name`` is a time word with a counter's suffix (``date_id``, ``DayIdx``)."""
    return bool(_TIME_INDEX_NAME.search(re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name)))


def is_time_counter(
    name: str, first: int, last: int, distinct: int, *, repeated: bool = False
) -> bool:
    """Whether a column named ``name`` of ``distinct`` different whole numbers from ``first`` to
    ``last`` counts days or periods: it is named like a time and runs through consecutive
    numbers, a few of them missing. A column whose values repeat over rows (``repeated``) must
    also be named like a counter, since a year or an age repeats over rows just as well."""
    if not is_time_name(name) or last - first + 1 > COUNTER_SPREAD * distinct:
        return False
    return not repeated or is_counter_name(name)


def _spread(values: pd.Series) -> pd.Series:
    """About ``_SAMPLE`` values spread over the whole column: the head of a sorted file is not
    representative."""
    picks = np.linspace(0, len(values) - 1, min(len(values), _SAMPLE)).astype(int)
    return values.iloc[picks]


def is_day_first(s: pd.Series) -> bool:
    """Whether the strings of ``s`` put the day before the month (``25-12-2012``): the first
    field is above 12 somewhere and the second never is. Otherwise month first, as in ISO and
    US dates."""
    if pd.api.types.is_datetime64_any_dtype(s.dtype) or pd.api.types.is_numeric_dtype(s.dtype):
        return False
    fields = _spread(s.dropna().astype(str)).str.extract(_DAY_MONTH).dropna().astype(int)
    return bool(len(fields) and (fields[0] > 12).any() and not (fields[1] > 12).any())


def looks_like_dates(nonnull: pd.Series, need_year: bool = False) -> bool:
    """Whether the non-missing strings of a column are dates: enough of a sample carries a year,
    a month name or a time, and parses as a date other than a plain number. ``need_year``: it
    must be the year (a time or a month alone would be dated by today's clock)."""
    if len(nonnull) < _MIN_VALUES:
        return False
    sample = _spread(nonnull).astype(str)
    sample = sample.where(sample.str.len() <= _MAX_DATE_CHARS, "")
    signal = _YEAR_SIGNAL if need_year else _DATE_SIGNAL
    needed = _MIN_PARSED if need_year else _MIN_SIGNAL
    signalled = sample.str.contains(signal, regex=True)
    if signalled.mean() < needed and not (
        (signalled | sample.str.contains(_TWO_DIGIT_YEAR, regex=True)).mean() >= needed
        and sample.str.contains(_WIDE_FIELD, regex=True).mean() >= _MIN_SPREAD
    ):
        return False
    plain = sample.str.match(_PLAIN_NUMBER)
    parsed = parse_datetimes(sample)
    return bool((parsed.notna() & ~plain).mean() >= _MIN_PARSED)


_FIRST_YEAR, _LAST_YEAR = 1678, 2261  # the years a nanosecond timestamp holds


def parse_datetimes(s: pd.Series, dayfirst: bool | None = None) -> pd.Series:
    """Parse ``s`` as datetimes, leaving unparseable values as NaT.

    Japanese dates (``2024年3月5日``) are understood, and so is a date with a month name joined to
    its time by a colon (``29JAN14:00:00:00``, as SAS writes one). ``dayfirst`` says whether
    ``02-10-2012`` is the 2nd of October; left as ``None`` it is read from ``s``
    (``is_day_first``), so give the value found on the training data when parsing a batch that
    may be small. Values are naive unless the strings carry differing UTC offsets (e.g. across a
    DST change); those cannot share one naive dtype, so the whole column is converted to tz-aware
    UTC instead of raising.
    """
    if pd.api.types.is_numeric_dtype(s.dtype):
        return pd.to_datetime(s, errors="coerce")
    if pd.api.types.is_datetime64_any_dtype(s.dtype):
        return pd.to_datetime(s, errors="coerce", format="mixed")
    if dayfirst is None:
        dayfirst = is_day_first(s)
    index = s.index
    s = s.where(s.astype(str).str.len() <= _MAX_DATE_CHARS)
    s = s.astype(str).str.replace(_JAPANESE_DATE, r"\1-\2-\3", regex=True).where(s.notna())
    s = s.str.replace(_COLON_BEFORE_TIME, r"\1 \2", regex=True)
    s = s.reset_index(drop=True)
    try:
        out = _read(s, dayfirst, utc=False)
    except (ValueError, TypeError):  # "Mixed timezones detected"
        out = _read(s, dayfirst, utc=True)
    out.index = index
    return _past_century(out, s.set_axis(index))


def _now() -> pd.Timestamp:
    """The clock of ``_past_century`` (a function so that a test can set it)."""
    return pd.Timestamp.now()


_reference: ContextVar[pd.Timestamp | None] = ContextVar("reference_date", default=None)


@contextmanager
def reference_date(now: pd.Timestamp | None) -> Iterator[None]:
    """Read two-digit years as of ``now`` (the date a model was fitted on) instead of today;
    None: as of today."""
    token = _reference.set(now)
    try:
        yield
    finally:
        _reference.reset(token)


def has_two_digit_year(s: pd.Series) -> bool:
    """Whether some string of ``s`` is a date with the year in two digits (``2/20/15``)."""
    if pd.api.types.is_datetime64_any_dtype(s.dtype) or pd.api.types.is_numeric_dtype(s.dtype):
        return False
    return bool(s.dropna().astype(str).str.match(_TWO_DIGIT_DATE).any())


def _past_century(out: pd.Series, s: pd.Series) -> pd.Series:
    """``out`` with the dates whose strings ``s`` give the year in two digits (``2/20/15``) moved
    back 100 years when they are more than a year after today: the parser reads 27 to 68 as 2027
    to 2068, but a column of such dates holds the years up to now (a film of 1938 is not one of
    2038). A date up to a year ahead is kept, since schedules and forecasts exist, and so a
    reading does not change from one day to the next; it still changes when a date a little over a
    year ahead comes within the year as time passes. Dates with four-digit years are left as they
    are, the future ones too."""
    short = s.astype(str).str.match(_TWO_DIGIT_DATE).fillna(False).to_numpy(bool)
    cutoff = (_reference.get() or _now()).normalize() + pd.Timedelta(
        days=366
    )  # the whole day, whatever the hour
    cutoff = cutoff.tz_localize(out.dt.tz) if out.dt.tz else cutoff
    future = short & (out.dt.normalize() > cutoff).to_numpy(bool)
    if future.any():
        out = out.copy()
        out[future] = out[future] - pd.DateOffset(years=100)
    return out


def _read(s: pd.Series, dayfirst: bool, utc: bool) -> pd.Series:
    """Strings as datetimes. One format, guessed from the first value and agreeing with
    ``dayfirst``, reads most columns in a single vectorised pass; the values it misses are read
    one by one, and a value that starts with the year is never read day first."""
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns, UTC]" if utc else "datetime64[ns]")
    present = s.dropna()
    first = present.iloc[0] if len(present) else ""
    first_day = dayfirst and not _YEAR_FIRST.match(first)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # "Parsing dates in %d/%m/%Y format ..."
        fmt = guess_datetime_format(first, dayfirst=first_day)
    if fmt and first_day == bool(re.search("%d.*%m", fmt)):
        out = pd.to_datetime(s, errors="coerce", format=fmt, utc=utc)
    missed = out.isna() & s.notna()
    if missed.any():
        year_first = s.str.match(_YEAR_FIRST).fillna(False).to_numpy(bool)
        for rows, day_first in ((missed & year_first, False), (missed & ~year_first, dayfirst)):
            if rows.any():
                found = pd.to_datetime(
                    s[rows], errors="coerce", format="mixed", dayfirst=day_first, utc=utc
                )
                # A month name alone is read as year 1: outside what the column can hold.
                out[rows] = found.where(found.dt.year.between(_FIRST_YEAR, _LAST_YEAR))
    return out


def _convert_strictly(s: pd.Series, column: str, to: str, convert) -> pd.Series:
    converted = convert(s)
    failed = int((converted.isna() & s.notna()).sum())
    if failed:
        raise ValueError(f"{failed} values in '{column}' cannot be converted to {to}")
    return converted


def change_column_type(df: pd.DataFrame, column: str, to: ColumnType) -> pd.DataFrame:
    """Return a copy of ``df`` with ``column`` converted; bad values raise, never become NaN."""
    if to not in ("numeric", "categorical", "text", "datetime"):
        raise ValueError(f"unknown column type '{to}'")
    if column not in df.columns:
        raise KeyError(column)
    out = df.copy()
    s = out[column]
    if to == "numeric":
        out[column] = _convert_strictly(s, column, to, lambda v: pd.to_numeric(v, errors="coerce"))
    elif to == "datetime":
        out[column] = _convert_strictly(s, column, to, parse_datetimes)
    elif to == "categorical":
        out[column] = s.astype("category")
    else:
        out[column] = s.astype(str)
    return out
