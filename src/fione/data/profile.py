"""Dataset profiling (EDA): per-column kind, statistics, correlations and target-leak suspects.

Kind inference (first matching rule wins; ``n`` = non-null values, ``u`` = distinct ones):

1. ``constant``: ``u == 0``, or ``u == 1`` on every row (all-null columns, and every column of a
   single-row frame). One value on some rows and missing on the others is a flag (``Yes`` or
   blank), a ``categorical`` column: the gaps tell the rows apart.
2. ``categorical``: bool and ``category`` dtypes.
3. ``datetime``: datetime64 dtype; also string/object columns, judged on a deterministic spread
   sample of at most 1000 non-null values (at least 5 required), where at least 95% parse as
   dates, none of the counted ones is a plain number or fraction (``-1``, ``1.5``, ``1/2``),
   and at least 50% show a date signal: a 4-digit year (19xx/20xx), an English month name,
   ``<n>月`` or a ``hh:mm:ss`` time. So ``1-2``, ``3:2``, ``12-100`` and ``20240101`` are not dates.
4. Integer dtype: ``id`` if ``u == n`` and ``n >= 20``; ``categorical`` if ``u <= 10`` and
   ``u / n <= 0.05`` (0/1 flags, small codes); otherwise ``numeric``.
5. Other numeric dtype (floats): ``numeric``. Floats are never ``id``.
6. String/object: ``list`` if the values are JSON lists of numbers (``number_list_shape``:
   ``[1, 2]`` or ``[[1, 2], [3, 4]]``, judged on a spread sample), whatever their count; ``id``
   if ``u == n`` and ``n >= 20`` and the values are not prose (``is_prose``: comments that are
   all different are ``text``); ``text`` if ``u`` is 1000 or more and the values are prose (a
   search query that repeats); ``categorical`` if ``u / n <= 0.5`` or ``u <= 50``; ``text`` if
   the mean string length is above 30; ``categorical`` if ``u <= 1000``; ``text`` otherwise.

Statistics (``stats``, ``histogram``, ``outlier_rate``) are filled for ``numeric`` columns and for
integer-coded ``categorical`` columns (their numeric dtype makes the mean of a 0/1 flag
meaningful); non-finite values are ignored there. Missing values never count as values.
The outlier rate uses the IQR rule: values outside ``[Q1 - 1.5 IQR, Q3 + 1.5 IQR]``. Consumers
must ignore ``outlier_rate`` unless ``kind == "numeric"``: for a 0/1 flag with a minority below 25%
the IQR is 0, so the rate merely equals the minority fraction.

Correlations need at least ``_CORR_MIN_PERIODS`` rows where both columns are present, so two sparse
columns that overlap on a couple of rows cannot report a spurious ``r = +-1``. A table with more
than ``_CORR_MAX_COLUMNS`` numeric columns lists none: the pairs grow with the square of the
columns, in time and memory, and among that many the strongest are rarely the ones to look at.
"""

import itertools
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import pandas as pd
from pandas.api import types as pdt

from fione.data.frames import ID_WORD, _spread, looks_like_dates, parse_datetimes
from fione.engine.prep import (
    REPEATED_PROSE_VALUES,
    Task,
    infer_task,
    integer_date_format,
    is_prose,
    number_list_shape,
)

Kind = Literal["numeric", "categorical", "text", "datetime", "id", "constant", "list"]

_HISTOGRAM_BINS = 20
_TOP_VALUES = 10
_TOP_CORRELATIONS = 20
_ID_MIN_ROWS = 20
# Values written as a hex hash (md5, sha1, sha256): an id however long, never text
_HEX_HASH = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_HASH_SHARE = 0.95  # of the values judged
_HASH_SAMPLE = 1_000
_CORR_MIN_PERIODS = 10
_CORR_MAX_COLUMNS = 1000
_LEAK_CORRELATION = 0.99
_LEAK_MIN_ROWS = 20
_DETERMINES_MIN_SINGLES = 2
# A column that holds a placeholder (nothing, or one value) on most rows and a value only on rows
# of one class: what is filled in once the answer is known (who helped, why it ended). Its other
# rows must be at least this share of that class's rows: a sparse number whose few rows are of
# one class by chance covered at most 4.8% of its class over the local tables, a field filled in
# after the outcome 28% and more.
_ONE_CLASS_SHARE = 0.10
# ... and the other classes must be absent from those rows beyond chance: if the other classes are
# a share q of the rows, n rows hold none of them with probability (1 - q) ** n; above this, the
# rows of a column filled on a tenth of a table whose rare class is 0.6% would count (0.3%)
_ONE_CLASS_CHANCE = 1e-4
_SCORE_BINS = 64
_SCORE_SMOOTHING = 10.0
_SCORE_MARGIN = 0.10
_SCORE_MAX_CLASSES = 100  # the one-vs-rest AUCs cost one pass per class
# score -> (threshold, chance)
_SCORE_THRESHOLDS = {"classification": (0.95, 0.5), "regression": (0.90, 0.0)}

IDENTICAL = "identical to target"
DETERMINES = "value determines target"
CORRELATED = "near-perfect correlation with target"
PREDICTS_ALONE = "predicts the target on its own"
ORDERED_BY_TARGET = "row order follows the target"
ONE_CLASS = "its values come with one class only"
IN_PATH = "a path under a folder named as the target"
# reasons that only warn: a legitimate strong column can score as high as a leak
SCORE_REASONS = frozenset({CORRELATED, PREDICTS_ALONE, ORDERED_BY_TARGET, ONE_CLASS})
_LEAK_CODES = {
    IDENTICAL: "identical",
    CORRELATED: "correlated",
    DETERMINES: "determines",
    PREDICTS_ALONE: "predicts_alone",
    ORDERED_BY_TARGET: "ordered",
    ONE_CLASS: "one_class",
    IN_PATH: "in_path",
}
LEAK_STRONG = 0.99
# A number target that is a column times a rate that a few categories fix (an amount in a currency
# times the rate of the currency and the period): the share of the variation of its logarithm that
# the categories explain once the column's logarithm is taken off, at least ``_DERIVED_SHARE`` of
# it, while the categories alone explain at most ``_DERIVED_ALONE`` of it.
_DERIVED_SHARE = 0.99
_DERIVED_ALONE = 0.9
_DERIVED_MAX_LEVELS = 300  # a key column of more values is a name, not a category
_DERIVED_MIN_GROUP = 20  # rows per combination of keys, on average
_DERIVED_ROWS = 50_000
_DERIVED_NUMBERS = 15  # number columns looked at
_DERIVED_SINGLES = 8  # key columns that are combined in pairs
_DERIVED_RATIO = 0.001  # of the variation of log(target) that the ratio to the column must keep
_DERIVED_RATE = 0.9  # of the variation of the ratio that the categories must explain
_DERIVED_SECS = 1.0  # the search for such columns stops after this long
# A target that two columns with few values fix together (every combination of their values, over
# at least ``_PAIRED_MIN_GROUP`` rows, has one target value, and the combinations cover
# ``_PAIRED_SHARE`` of the rows) while neither fixes it alone: the AND of two decisions, a code made
# of two letters. The ``_PAIRED_TOP`` columns that leave the target least uncertain are paired.
_PAIRED_MAX_VALUES = 10  # values of a column, a missing one counted
_PAIRED_MAX_CLASSES = 20
_PAIRED_MIN_GROUP = 20
_PAIRED_SHARE = 0.99
_PAIRED_TOP = 12
_PAIRED_ROWS = 100_000
_PAIRED_RANK_ROWS = 20_000  # rows the columns are ranked on
_PAIRED_SECS = 1.0
# A number target that two number columns compute: on the rows that hold all three above 0, at
# least ``_PRODUCT_SHARE`` of them are within ``_PRODUCT_TOLERANCE`` (5%) of a fixed multiple of the
# product of the two, or of their ratio (a price as the price per area times the area; any
# multiple, so the units do not matter). The target must vary (more than ``_PRODUCT_MIN_VALUES``
# values, at most ``_PRODUCT_NARROW`` of the rows within 5% of its median: a timestamp or an index
# near 100 is within 5% of any steady ratio), the rows must hold ``_PRODUCT_MIN_ROWS`` different
# combinations of the three values (yearly figures repeated on every day are few), and on them
# neither a constant nor one column alone may be such a multiple of the target (a target fixed where
# one measure is recorded in two units; two series that trend alike).
_PRODUCT_SHARE = 0.9
_PRODUCT_TOLERANCE = float(np.log(1.05))
_PRODUCT_MIN_VALUES = 20
_PRODUCT_NARROW = 0.5
_PRODUCT_MIN_ROWS = 1_000
_PRODUCT_ROWS = 50_000
_PRODUCT_TOP = 15  # number columns paired: the ones most correlated with the target in logarithms
_PRODUCT_MAX = 3  # pairs named
_PRODUCT_SECS = 1.0
# A number target that is the sum or the difference of two number columns plus a fixed number (a
# total of two parts; a change since a value known earlier; a duration as an end less a start): on
# at least ``_SUM_SHARE`` of the rows that hold all three, within ``_SUM_TOLERANCE`` of the target's
# standard deviation of a fixed number, plus room for the rounding of the values as recorded (cents
# add up within a few cents). As a sum is exact, the tolerance is narrow. Candidates are the pairs
# whose second column is nearly a linear function of the target less the first (|r| above
# ``_SUM_LINK``), among the first ``_SUM_COLUMNS`` number columns: a column that differs from the
# target by a small change is not correlated with that change, so a ranking by correlation would
# miss it. The same rules on the rows, the different combinations and one column alone apply as
# to a product.
_SUM_SHARE = 0.99
_SUM_TOLERANCE = 1e-3
_SUM_LINK = 0.999
_SUM_COLUMNS = 60
_SUM_ROWS = 20_000


def leak_code(reason: str) -> str:
    """A leak suspect's reason as its stable code (``leak_correlated``, ...), the key of the
    translated message about it."""
    return "leak_" + _LEAK_CODES.get(reason, "other")


def forecast_leaks(suspects: list, known: list[str] | None) -> list:
    """``suspects`` as they apply to a ``forecast_rows`` table whose "known" columns are
    ``known`` (None for any other table: all of them). There a column that fixes the target is
    no leak unless named; the reasons that only warn stay."""
    if known is None:
        return suspects
    return [s for s in suspects if s.reason in SCORE_REASONS or s.column in known]


@dataclass
class ColumnProfile:
    name: str
    kind: Kind
    missing_rate: float
    n_unique: int
    stats: dict | None
    histogram: list[tuple[float, int]] | None
    top_values: list[tuple[str, int]] | None
    outlier_rate: float | None
    mean_length: float | None = (
        None  # characters per value, of a ``text`` column the engine reads as prose
    )
    span: int | None = None  # last - first + 1 of a column of whole numbers (integer type)
    list_numbers: float | None = None  # numbers per value, on average, of a ``list`` column


@dataclass
class LeakSuspect:
    column: str
    reason: str
    score: float


@dataclass
class DerivedTarget:
    """A number target that may be computed from ``column`` and the categories ``keys``: within
    each combination of ``keys`` it is nearly a fixed multiple of ``column`` (``share`` of the
    variation of its logarithm is explained)."""

    column: str
    keys: tuple[str, ...]
    share: float


@dataclass
class PairedTarget:
    """A target that the columns ``first`` and ``second`` fix together: every combination of their
    values has one target value (``share`` of the rows lie in such combinations)."""

    first: str
    second: str
    share: float


@dataclass
class ProductTarget:
    """A number target that ``first`` and ``second`` compute: nearly a fixed multiple of their
    product (``op`` "*") or of ``first / second`` (``op`` "/"), or exactly their sum (``op`` "+")
    or ``first - second`` (``op`` "-") plus a fixed number, on ``share`` of the ``rows`` that
    hold all three."""

    first: str
    second: str
    op: Literal["*", "/", "+", "-"]
    share: float
    rows: int


@dataclass
class DatasetProfile:
    n_rows: int
    n_cols: int
    columns: list[ColumnProfile]
    correlations: list[tuple[str, str, float]]
    leak_suspects: list[LeakSuspect]
    leak_partial: bool = False  # the leak check's time budget ran out before every column
    derived: DerivedTarget | None = None  # see ``derived_target``
    derived_cut: bool = False  # the search for it ran out of time: do not keep the result
    paired: PairedTarget | None = None  # see ``paired_target``
    paired_cut: bool = False  # the search for it ran out of time: do not keep the result
    products: list[ProductTarget] = field(default_factory=list)  # see ``product_target``
    products_cut: bool = False  # the search for them ran out of time: do not keep the result


@dataclass
class LeakCheck:
    suspects: list[LeakSuspect]
    partial: bool
    derived: DerivedTarget | None = None
    derived_cut: bool = False  # ``derived_target`` ran out of time (not a ``partial`` check)
    paired: PairedTarget | None = None
    paired_cut: bool = False  # ``paired_target`` ran out of time
    products: list[ProductTarget] = field(default_factory=list)
    products_cut: bool = False  # ``product_target`` ran out of time


def _is_plain_numeric(dtype) -> bool:
    return pdt.is_numeric_dtype(dtype) and not pdt.is_bool_dtype(dtype)


def _as_float(s: pd.Series) -> np.ndarray:
    """Float64 view of a numeric series with missing and infinite values as NaN."""
    arr = s.to_numpy(dtype="float64", na_value=np.nan)
    return np.where(np.isfinite(arr), arr, np.nan)


def _holds_hashes(nonnull: pd.Series) -> bool:
    """Whether ``_HASH_SHARE`` of the values (``_HASH_SAMPLE`` of them, spread over the column) are
    hex hashes of 32, 40 or 64 characters."""
    values = nonnull.astype(str)
    if len(values) > _HASH_SAMPLE:
        values = values.iloc[np.linspace(0, len(values) - 1, _HASH_SAMPLE).astype(int)]
    return bool(values.map(lambda v: _HEX_HASH.fullmatch(v) is not None).mean() >= _HASH_SHARE)


# A statistic of a column, named as Join with summarize names it (Amount_sum; a _2 follows a name
# that repeats)
_SUMMARY_NAME = re.compile(r"(.+)_(?:mean|min|max|sum|std|last)(?:_\d+)?")


def _is_summary_of_a_measure(name: str) -> bool:
    """Whether ``name`` is a statistic of a column that is not an id: a sum of sales per store
    differs from store to store as an id does, but it is a measure (the least or the most of an
    id is still an id)."""
    found = _SUMMARY_NAME.fullmatch(name)
    return found is not None and not ID_WORD.search(found[1])


def _infer_kind(nonnull: pd.Series, n_unique: int, n_missing: int = 0, name: str = "") -> Kind:
    n = len(nonnull)
    if n_unique == 0 or (n_unique == 1 and not n_missing):
        return "constant"
    if n_unique == 1:
        return "categorical"
    dtype = nonnull.dtype
    if pdt.is_bool_dtype(dtype) or isinstance(dtype, pd.CategoricalDtype):
        return "categorical"
    if pdt.is_datetime64_any_dtype(dtype):
        return "datetime"
    if pdt.is_numeric_dtype(dtype):
        if pdt.is_integer_dtype(dtype):
            if n_unique == n and n >= _ID_MIN_ROWS and not _is_summary_of_a_measure(name):
                # a clock with one reading per row (20141021, a Unix time) is not a row's name
                return "numeric" if integer_date_format(nonnull) else "id"
            if n_unique <= 10 and n_unique / n <= 0.05:
                return "categorical"
        return "numeric"
    if looks_like_dates(nonnull):
        return "datetime"
    if number_list_shape(nonnull):
        return "list"  # read as numbers, however often its values repeat
    if n_unique == n and n >= _ID_MIN_ROWS:
        return "text" if is_prose(nonnull) else "id"
    if n_unique >= REPEATED_PROSE_VALUES and is_prose(nonnull):
        return "text"  # a short text that repeats, such as a search query
    if n_unique / n <= 0.5 or n_unique <= 50:
        return "categorical"
    if nonnull.astype(str).str.len().mean() > 30:
        # a hash per row that repeats now and then (a purchase id) is a name, not words
        return "id" if _holds_hashes(nonnull) else "text"
    return "categorical" if n_unique <= 1000 else "text"


def _numeric_details(
    nonnull: pd.Series,
) -> tuple[dict | None, list[tuple[float, int]] | None, float | None]:
    arr = _as_float(nonnull)
    arr = arr[~np.isnan(arr)]
    if arr.size == 0:
        return None, None, None
    q1, median, q3 = np.percentile(arr, [25, 50, 75])
    stats = {
        "mean": float(arr.mean()),
        "std": float(arr.std(ddof=1)) if arr.size > 1 else 0.0,
        "min": float(arr.min()),
        "q25": float(q1),
        "median": float(median),
        "q75": float(q3),
        "max": float(arr.max()),
    }
    try:
        counts, edges = np.histogram(arr, bins=_HISTOGRAM_BINS)
    except ValueError:  # values within float noise of one number: too close to cut into bins
        counts = np.zeros(_HISTOGRAM_BINS, dtype=int)
        counts[0] = arr.size
        edges = np.linspace(arr.min(), arr.max(), _HISTOGRAM_BINS + 1)
    histogram = [(float(left), int(c)) for left, c in zip(edges[:-1], counts, strict=True)]
    iqr = q3 - q1
    outside = (arr < q1 - 1.5 * iqr) | (arr > q3 + 1.5 * iqr)
    return stats, histogram, float(outside.mean())


def _top_values(counts: pd.Series) -> list[tuple[str, int]]:
    # first-appearance order + stable sort keep ties deterministic
    top = counts.sort_values(ascending=False, kind="stable").head(_TOP_VALUES)
    return [(str(value), int(count)) for value, count in top.items()]


def _profile_column(name: str, s: pd.Series) -> ColumnProfile:
    nonnull = s.dropna()
    counts = nonnull.value_counts(sort=False)
    counts = counts[counts > 0]  # category dtype lists unused categories with a zero count
    n_unique = len(counts)
    kind = _infer_kind(nonnull, n_unique, len(s) - len(nonnull), name)
    stats = histogram = top_values = outlier_rate = None
    if kind in ("numeric", "categorical") and _is_plain_numeric(nonnull.dtype):
        stats, histogram, outlier_rate = _numeric_details(nonnull)
    if kind in ("categorical", "text", "id"):
        top_values = _top_values(counts)
    span = None
    if len(nonnull) and pdt.is_integer_dtype(nonnull.dtype):
        span = int(nonnull.max()) - int(nonnull.min()) + 1
    mean_length = None
    if kind == "text" and is_prose(nonnull):
        mean_length = float(nonnull.astype(str).str.len().mean())
    list_numbers = None
    if kind == "list":  # the commas of a value, plus one: its numbers (of every inner list)
        judged = _spread(nonnull.astype(str))  # a file sorted by length: its whole range
        list_numbers = float((judged.str.count(",") + 1).mean())
    return ColumnProfile(
        name=name,
        kind=kind,
        missing_rate=float(s.isna().mean()) if len(s) else 0.0,
        n_unique=n_unique,
        stats=stats,
        histogram=histogram,
        top_values=top_values,
        outlier_rate=outlier_rate,
        mean_length=mean_length,
        span=span,
        list_numbers=list_numbers,
    )


def _correlations(df: pd.DataFrame, columns: list[ColumnProfile]) -> list[tuple[str, str, float]]:
    names = [c.name for c in columns if c.kind == "numeric"]
    if not 2 <= len(names) <= _CORR_MAX_COLUMNS:
        return []
    matrix = (
        pd.DataFrame({n: _as_float(df[n]) for n in names})
        .corr(min_periods=_CORR_MIN_PERIODS)
        .to_numpy()
    )
    rows, cols = np.triu_indices(len(names), k=1)
    pairs = [
        (names[i], names[j], float(r))
        for i, j, r in zip(rows, cols, matrix[rows, cols], strict=True)
        if np.isfinite(r)
    ]
    pairs.sort(key=lambda p: (-abs(p[2]), p[0], p[1]))
    return pairs[:_TOP_CORRELATIONS]


def _same_values(a: pd.Series, b: pd.Series) -> bool:
    if _is_plain_numeric(a.dtype) and _is_plain_numeric(b.dtype):
        return bool((_as_float(a) == _as_float(b)).all())
    return bool((a.astype(str).to_numpy() == b.astype(str).to_numpy()).all())


def _only_unusual_targets(singles: pd.Series, target: pd.Series) -> bool:
    """Whether the rows with a value of their own (``singles``) hold, at least
    ``_DETERMINES_MIN_SINGLES`` of them and ``LEAK_STRONG`` of them, a target other than the
    most common one of ``target``: the value tells these rows from the rest."""
    unusual = singles != target.mode().iloc[0]
    return int(unusual.sum()) >= _DETERMINES_MIN_SINGLES and float(unusual.mean()) >= LEAK_STRONG


def _one_class_share(s: pd.Series, t: pd.Series) -> float | None:
    """The share of a class's rows that ``s`` marks, when it holds a placeholder (missing, or its
    most common value) on more than half the rows with a target, and on every other row (at least
    ``_LEAK_MIN_ROWS``) that one class while the placeholder rows hold several; else None, and
    None too under ``_ONE_CLASS_SHARE`` or for all of the class's rows."""
    known = t.notna().to_numpy()
    s, t = s[known], t[known]
    if s.isna().mean() > 0.5:
        placeholder = s.isna()
    else:
        mode = s.mode(dropna=True)
        if mode.empty or (s == mode.iloc[0]).mean() <= 0.5:
            return None
        placeholder = (s == mode.iloc[0]) | s.isna()
    others = t[~placeholder.to_numpy()]
    if len(others) < _LEAK_MIN_ROWS or others.nunique() != 1:
        return None
    if t[placeholder.to_numpy()].nunique() < 2:
        return None
    # rows that miss the other classes only by chance: of a rare class, many rows hold none
    if (1 - (t != others.iloc[0]).mean()) ** len(others) > _ONE_CLASS_CHANCE:
        return None
    share = len(others) / int((t == others.iloc[0]).sum())
    # all the rows of the class: the column tells that class from the rest, which the score on
    # the column alone finds and measures
    return share if _ONE_CLASS_SHARE <= share < 1 else None


def _under_target(sp: pd.Series, tp: pd.Series) -> bool:
    """Whether the column is a path whose top folder names the target on (nearly) every row, as
    the ``path`` of a ZIP of documents does for its ``folder``."""
    if pdt.infer_dtype(sp) != "string":
        return False
    under = (path.startswith(f"{folder}/") for path, folder in zip(sp, tp, strict=True))
    first = list(itertools.islice(under, _LEAK_MIN_ROWS))
    if not any(first):  # the usual column: not every row is read
        return False
    return tp.nunique() >= 2 and np.mean(first + list(under)) >= LEAK_STRONG


def _leak_reason(
    col: ColumnProfile, s: pd.Series, t: pd.Series, t_float: np.ndarray | None
) -> tuple[str, float] | None:
    paired = (s.notna() & t.notna()).to_numpy()
    if not paired.any():
        return None
    sp, tp = s[paired], t[paired]
    # a column that has a value on a few rows only is not a copy of the target on those, nor one
    # whose rows all hold one target value: a constant there equals the target by chance (a
    # sparse column of zeros where the rare class is absent from the sample)
    if (
        paired.sum() >= min(_LEAK_MIN_ROWS, int(t.notna().sum()))
        and tp.nunique() >= 2
        and _same_values(sp, tp)
    ):
        return IDENTICAL, 1.0
    if t_float is not None and _is_plain_numeric(s.dtype):
        x, y = _as_float(sp), t_float[paired]
        ok = ~np.isnan(x) & ~np.isnan(y)
        x, y = x[ok], y[ok]
        if x.size >= 3 and x.std() > 0 and y.std() > 0:
            r = abs(float(np.corrcoef(x, y)[0, 1]))
            if r >= _LEAK_CORRELATION:
                return CORRELATED, r
    if _determines(col, s, sp, tp):
        return DETERMINES, 1.0
    if infer_task(t.dropna()) == "classification" and (share := _one_class_share(s, t)):
        return ONE_CLASS, share
    return None


def _determines(col: ColumnProfile, s: pd.Series, sp: pd.Series, tp: pd.Series) -> bool:
    """Whether each value of the column (``sp``, on the rows ``tp`` of the target also holds)
    comes with one target value: a value seen on 2+ rows that fixes the target is the evidence;
    so is a value seen on one row only when, on every such row, the target is not its usual one
    (a column that holds the target on the few rows where it is not 0)."""
    n_values = int(s.notna().sum())
    if not (
        n_values >= _LEAK_MIN_ROWS and 2 <= col.n_unique <= 0.5 * n_values and tp.nunique() >= 2
    ):
        return False
    pairs = pd.DataFrame({"value": sp.to_numpy(), "target": tp.to_numpy()})
    once = ~pairs["value"].duplicated(keep=False)
    repeated = pairs[~once].drop_duplicates()
    return bool(
        repeated["value"].is_unique
        and (repeated["target"].nunique() >= 2 or _only_unusual_targets(pairs["target"][once], tp))
    )


def exact_suspects(
    df: pd.DataFrame, columns: list[ColumnProfile], target: str, skip: tuple[str, ...] = ()
) -> list[LeakSuspect]:
    """The columns of ``df`` that give ``target`` away exactly: the same values (``IDENTICAL``)
    or a value that fixes it (``DETERMINES``); the scores and the correlation are not looked at.
    For a column the proposal checks besides the target, such as the event of a survival time
    (a column of 1 - event, or of the cause of the event). ``skip``: columns not to check."""
    t = df[target]
    suspects = []
    for col in columns:
        if col.name in (target, *skip) or col.kind in ("id", "constant"):
            continue
        s = df[col.name]
        paired = (s.notna() & t.notna()).to_numpy()
        if not paired.any():
            continue
        sp, tp = s[paired], t[paired]
        if (
            paired.sum() >= min(_LEAK_MIN_ROWS, int(t.notna().sum()))
            and tp.nunique() >= 2
            and _same_values(sp, tp)
        ):
            suspects.append(LeakSuspect(col.name, IDENTICAL, 1.0))
        elif _determines(col, s, sp, tp):
            suspects.append(LeakSuspect(col.name, DETERMINES, 1.0))
    return suspects


def _value_suspects(
    df: pd.DataFrame, columns: list[ColumnProfile], target: str
) -> list[LeakSuspect]:
    """The checks on the values: a path under the target's folder (the only one made of an id
    column too: paths are unique), identical, determines and the Pearson correlation."""
    t = df[target]
    t_float = _as_float(t) if _is_plain_numeric(t.dtype) else None
    suspects = []
    for col in columns:
        if col.name == target or col.kind == "constant":
            continue
        s = df[col.name]
        both = (s.notna() & t.notna()).to_numpy()
        if _under_target(s[both], t[both]):
            suspects.append(LeakSuspect(col.name, IN_PATH, 1.0))
            continue
        if col.kind == "id":
            continue
        found = _leak_reason(col, s, t, t_float)
        if found:
            suspects.append(LeakSuspect(col.name, found[0], found[1]))
    return suspects


def _ordered_values(s: pd.Series, kind: Kind) -> np.ndarray | None:
    """Float values of ``s`` (NaN where missing) when it is ordered, else ``None``. Strings
    that all parse as numbers count as numbers."""
    if kind == "datetime":
        parsed = s if pdt.is_datetime64_any_dtype(s.dtype) else parse_datetimes(s)
        if isinstance(parsed.dtype, pd.DatetimeTZDtype):
            parsed = parsed.dt.tz_convert(None)
        values = parsed.to_numpy().view("int64").astype("float64")  # in the column's own unit
        return np.where(parsed.isna().to_numpy(), np.nan, values)
    if pdt.is_bool_dtype(s.dtype) or isinstance(s.dtype, pd.CategoricalDtype):
        return None
    if _is_plain_numeric(s.dtype):
        return None if kind == "categorical" else _as_float(s)
    numbers = pd.to_numeric(s, errors="coerce")
    if numbers.notna().sum() < s.notna().sum():
        return None
    return _as_float(numbers)


def _value_bins(s: pd.Series) -> np.ndarray:
    """One bin per distinct value; missing values share a bin of their own."""
    codes, uniques = pd.factorize(s)
    return np.where(codes < 0, len(uniques), codes)


def _quantile_bins(values: np.ndarray) -> np.ndarray:
    """At most ``_SCORE_BINS`` quantile bins; NaN values share a bin of their own."""
    ok = ~np.isnan(values)
    bins = np.full(len(values), _SCORE_BINS, dtype=np.int64)
    if ok.any():
        edges = np.unique(np.quantile(values[ok], np.linspace(0, 1, _SCORE_BINS + 1)[1:-1]))
        bins[ok] = np.searchsorted(edges, values[ok], side="right")
    return bins


def _score_binnings(s: pd.Series, kind: Kind) -> list[np.ndarray]:
    """The ways ``s`` is binned for the score: quantile bins for ordered values, one bin per
    value otherwise. Whole numbers get both, since they may be codes rather than quantities."""
    values = _ordered_values(s, kind)
    if values is None:
        return [_value_bins(s)]
    binnings = [_quantile_bins(values)]
    present = values[~np.isnan(values)]
    if kind != "datetime" and np.array_equal(present, np.round(present)):
        binnings.append(_value_bins(s))
    return binnings


def _out_of_fold_means(bins: np.ndarray, y: np.ndarray, folds: np.ndarray) -> np.ndarray:
    """Each row's prediction: the smoothed mean of ``y`` in its bin over the other fold."""
    n_bins = int(bins.max()) + 1
    out = np.empty(len(y))
    for fold in (0, 1):
        fit, held = folds != fold, folds == fold
        prior = y[fit].mean()
        sums = np.bincount(bins[fit], weights=y[fit], minlength=n_bins)
        counts = np.bincount(bins[fit], minlength=n_bins)
        # a bin unseen in the other fold gets the prior
        out[held] = ((sums + _SCORE_SMOOTHING * prior) / (counts + _SCORE_SMOOTHING))[bins[held]]
    return out


def _auc(pred: np.ndarray, positive: np.ndarray) -> float | None:
    n_pos = int(positive.sum())
    n_neg = len(positive) - n_pos
    if n_pos == 0 or n_neg == 0:
        return None
    _, inverse, counts = np.unique(pred, return_inverse=True, return_counts=True)
    ranks = (np.cumsum(counts) - (counts - 1) / 2)[inverse]  # ties share their mean rank
    return float((ranks[positive].sum() - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg))


def single_column_score(
    s: pd.Series, kind: Kind, t: pd.Series, task: Task, *, seed: int = 0
) -> float | None:
    """How well ``s`` alone predicts ``t``, out of fold: the column is binned, each row is
    predicted by its bin's target mean over the other of two folds, and the predictions are
    scored by AUC (classification; the mean one-vs-rest AUC for more than two classes) or R^2.
    A whole-number column is binned both ways and keeps the better score. For more than two
    classes, a column that is missing exactly when the row is in one class (its is-missing
    indicator alone reaches ``LEAK_STRONG`` for that class) scores that AUC instead, since
    the mean dilutes it. ``None`` when the target leaves nothing to score, and for targets
    with more than ``_SCORE_MAX_CLASSES`` classes (one pass per class would not fit the
    budget).

    Known limitation: the smoothing pulls small bins towards the mean, which costs R^2 but not
    AUC. Regression leaks in fewer than roughly 5,000 rows therefore mostly score below the
    threshold (a noisy log of the target: about 0.87 at 3,000 rows, 0.6 at 1,000)."""
    if task == "regression":
        y = _as_float(t)
        keep = ~np.isnan(y)
    else:
        keep = t.notna().to_numpy()
        codes, _ = pd.factorize(t[keep])
    n = int(keep.sum())
    if n < 2:
        return None
    folds = np.empty(n, dtype=np.int64)
    folds[np.random.default_rng(seed).permutation(n)] = np.arange(n) % 2
    if task == "regression":
        y = y[keep]
        total = float(((y - y.mean()) ** 2).sum())
        if total == 0:
            return None

        def score(bins: np.ndarray) -> float | None:
            pred = _out_of_fold_means(bins, y, folds)
            return 1 - float(((y - pred) ** 2).sum()) / total

    else:
        n_classes = int(codes.max()) + 1
        if n_classes < 2 or n_classes > _SCORE_MAX_CLASSES:
            return None
        # both AUCs are symmetric in the labels, so which label is "positive" does not matter
        positives = [codes == k for k in ([1] if n_classes == 2 else range(n_classes))]

        def aucs_of(bins: np.ndarray) -> list[float]:
            aucs = [
                _auc(_out_of_fold_means(bins, positive.astype("float64"), folds), positive)
                for positive in positives
            ]
            return [a for a in aucs if a is not None]

        def score(bins: np.ndarray) -> float | None:
            aucs = aucs_of(bins)
            return float(np.mean(aucs)) if aucs else None

        missing = s[keep].isna().to_numpy()
        if n_classes > 2 and missing.any() and not missing.all():
            best = max(aucs_of(missing.astype(np.int64)), default=0.0)
            if best >= LEAK_STRONG:
                return best

    found = [v for v in map(score, _score_binnings(s[keep], kind)) if v is not None]
    return max(found, default=None)


def flag_scores(scores: dict[str, float], task: Task) -> set[str]:
    """Columns whose score is suspiciously high: at least ``LEAK_STRONG``, or at least the
    threshold and clearly above the best column below it (chance when there is none).

    Known limitation: a legitimate column just below the threshold raises the bar for every
    other column. Once the best column below the threshold scores 0.89 or more, only scores of
    ``LEAK_STRONG`` are flagged, so a dataset that one column already predicts well gets no
    warning for a leak that scores, say, 0.98. A leak beside a column at 0.949 needs 0.99,
    beside one at 0.95 it needs 0.95: the rule is not continuous."""
    threshold, chance = _SCORE_THRESHOLDS[task]
    baseline = max((v for v in scores.values() if v < threshold), default=chance)
    # rounded so that 0.99 - 0.89 counts as the full margin
    return {
        c
        for c, v in scores.items()
        if v >= LEAK_STRONG or (v >= threshold and round(v - baseline, 9) >= _SCORE_MARGIN)
    }


def derived_target(
    df: pd.DataFrame,
    columns: list[ColumnProfile],
    target: str,
    *,
    time_budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[DerivedTarget | None, bool]:
    """``(found, cut)``: the number column and the one or two category columns from which the
    number ``target`` may be computed (a pay in a currency from the amount, the currency and the
    period), or None, and whether the search was cut short by ``time_budget`` seconds.

    With ``y`` the target and ``x`` the column, on the rows where both are above 0 (at most
    ``_DERIVED_ROWS``) and ``r = log(y / x)``: the categories must explain at least
    ``_DERIVED_SHARE`` of the variation of ``log(y)`` in ``r`` and at least ``_DERIVED_RATE`` of
    the variation of ``r`` itself (a column that is the target but for noise has a ratio that no
    category explains), while they explain at most ``_DERIVED_ALONE`` of ``log(y)`` alone. The
    ratio must vary a little (``_DERIVED_RATIO`` of the variation of ``log(y)``: else the column
    is the target itself, which other checks name). The categories have 2 to
    ``_DERIVED_MAX_LEVELS`` values and ``_DERIVED_MIN_GROUP`` rows for each combination; one
    category is taken if it is enough, else the best pair of the ``_DERIVED_SINGLES`` best ones,
    if it leaves less than half of what that category leaves. The ``_DERIVED_NUMBERS`` columns
    most correlated with the target in logarithms are tried."""
    start = clock()
    budget = _DERIVED_SECS if time_budget is None else time_budget

    def late() -> bool:
        return clock() - start > budget

    if {c.name: c.kind for c in columns}.get(target) != "numeric":
        return None, False
    y = pd.to_numeric(df[target], errors="coerce").to_numpy(dtype="float64", na_value=np.nan)
    rows = np.flatnonzero(np.isfinite(y) & (y > 0))
    if len(rows) < _LEAK_MIN_ROWS * 25:
        return None, False
    if len(rows) > _DERIVED_ROWS:
        rows = np.sort(np.random.default_rng(0).choice(rows, _DERIVED_ROWS, replace=False))
    work = df.iloc[rows]
    log_y = np.log(y[rows])
    if not log_y.var() > 0:
        return None, False
    keys = [
        c.name
        for c in columns
        if c.kind in ("categorical", "text") and 2 <= c.n_unique <= _DERIVED_MAX_LEVELS
    ]
    candidates = []
    for c in columns:
        if late():
            return None, True
        if c.name == target or c.kind != "numeric" or not _is_plain_numeric(df[c.name].dtype):
            continue
        x = _as_float(work[c.name])
        good = np.isfinite(x) & (x > 0)
        if good.mean() < 0.9 or good.sum() < _LEAK_MIN_ROWS * 25:
            continue
        log_x = np.log(np.where(good, x, 1.0))
        link = abs(np.corrcoef(log_x[good], log_y[good])[0, 1])
        if np.isfinite(link):
            candidates.append((link, c.name, good, log_x))
    if not candidates or not keys:
        return None, False
    candidates.sort(key=lambda c: -c[0])
    codes: dict[str, np.ndarray] = {}

    def unexplained(values: np.ndarray, key: tuple[str, ...], good: np.ndarray) -> float:
        """The variation of ``values`` left within the combinations of ``key``, relative to its
        whole variation (1 when the combinations are too small to say)."""
        code = np.zeros(len(values), dtype=np.int64)
        for k in key:
            if k not in codes:
                codes[k] = pd.factorize(work[k])[0].astype(np.int64)
            code = code * (_DERIVED_MAX_LEVELS + 2) + (codes[k] + 1)
        code, levels = pd.factorize(code[good])
        if good.sum() < _DERIVED_MIN_GROUP * len(levels):
            return 1.0
        v = values[good]
        means = np.bincount(code, weights=v) / np.bincount(code)
        return float(((v - means[code]) ** 2).mean()) / float(v.var())

    best = None
    for _, name, good, log_x in candidates[:_DERIVED_NUMBERS]:
        ratio = log_y - log_x
        spread = float(ratio[good].var()) / float(log_y[good].var())  # relative to log(y)
        if spread < _DERIVED_RATIO:
            continue
        singles = []
        for k in keys:
            if late():
                return best, True
            singles.append((unexplained(ratio, (k,), good), k))
        singles.sort()
        left, key = singles[0][0], (singles[0][1],)
        if 1 - left * spread < _DERIVED_SHARE or 1 - left < _DERIVED_RATE:  # not enough: a pair
            alone, pair_left = left, left
            for pair in itertools.combinations([k for _, k in singles[:_DERIVED_SINGLES]], 2):
                if late():
                    return best, True
                found = unexplained(ratio, pair, good)
                if found < alone * 0.5 and found < pair_left:
                    pair_left, key = found, pair
            left = pair_left if len(key) == 2 else left
        share = 1 - left * spread
        if share >= _DERIVED_SHARE and 1 - left >= _DERIVED_RATE:
            if 1 - unexplained(log_y, key, good) <= _DERIVED_ALONE:
                if best is None or share > best.share:
                    best = DerivedTarget(name, tuple(sorted(key)), share)
    return best, False


def paired_target(
    df: pd.DataFrame,
    columns: list[ColumnProfile],
    target: str,
    *,
    time_budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[PairedTarget | None, bool]:
    """``(found, cut)``: the two columns that fix the target of 2 to ``_PAIRED_MAX_CLASSES``
    values together, or None, and whether the search was cut short by ``time_budget`` seconds
    (``_PAIRED_SECS``; nothing is found then). Of the columns with 2 to ``_PAIRED_MAX_VALUES``
    values (``_PAIRED_ROWS`` rows at most), the ``_PAIRED_TOP`` that leave the target least
    uncertain are paired. A pair counts when its combinations of ``_PAIRED_MIN_GROUP`` rows or
    more that hold one target value hold ``_PAIRED_SHARE`` of the rows of every target value
    (so a rare value, a flag on 0.3% of the rows, must be fixed too), and no column does so
    alone (one that fixes the target on every row is a value that determines it, which the leak
    check names)."""
    start = clock()
    budget = _PAIRED_SECS if time_budget is None else time_budget
    if target not in df.columns:
        return None, False
    rows = np.flatnonzero(df[target].notna().to_numpy())
    if len(rows) < _PAIRED_MIN_GROUP * 4:
        return None, False
    if len(rows) > _PAIRED_ROWS:
        rows = np.sort(np.random.default_rng(0).choice(rows, _PAIRED_ROWS, replace=False))
    y, _ = pd.factorize(df[target].iloc[rows])
    classes = int(y.max()) + 1
    if not 2 <= classes <= _PAIRED_MAX_CLASSES:
        return None, False

    def table(code: np.ndarray, size: int) -> np.ndarray:
        return np.bincount(code * classes + y, minlength=size * classes).reshape(size, classes)

    def fixed_share(counts: np.ndarray) -> float:
        """The least, over the target values, of the share of its rows that lie in combinations
        of enough rows that hold that value only."""
        total = counts.sum(1)
        pure = (counts.max(1) == total) & (total >= _PAIRED_MIN_GROUP)
        return float((counts[pure].sum(0) / counts.sum(0)).min())

    # The columns are ranked on a sample (fewer rows than the pairs are judged on: a table of
    # thousands of columns is ranked in a fraction of a second); only the best are read in full.
    few = rows
    if len(rows) > _PAIRED_RANK_ROWS:
        few = np.sort(np.random.default_rng(1).choice(rows, _PAIRED_RANK_ROWS, replace=False))
    y_few, _ = pd.factorize(df[target].iloc[few])
    candidates = [
        c.name
        for c in columns
        if c.name != target
        and c.kind not in ("constant", "text")
        and 2 <= c.n_unique <= _PAIRED_MAX_VALUES
    ]
    sample = df[candidates].iloc[few]  # one take of the rows for all the columns
    ranked = []
    for name in candidates:
        if clock() - start > budget:
            return None, True
        code, _ = pd.factorize(sample[name], use_na_sentinel=False)
        size = int(code.max()) + 1
        if not 2 <= size <= _PAIRED_MAX_VALUES:
            continue
        counts = np.bincount(code * classes + y_few, minlength=size * classes).reshape(
            size, classes
        )
        total = counts.sum(1)
        p = counts / np.maximum(total[:, None], 1)
        entropy = -(np.where(p > 0, p * np.log(np.where(p > 0, p, 1.0)), 0.0)).sum(1)
        ranked.append((float((total * entropy).sum() / len(few)), name))
    ranked.sort()
    codes, alone = {}, {}
    for _, name in ranked[:_PAIRED_TOP]:
        code, _ = pd.factorize(df[name].iloc[rows], use_na_sentinel=False)
        size = int(code.max()) + 1
        if not 2 <= size <= _PAIRED_MAX_VALUES:
            continue
        codes[name] = (code.astype(np.int64), size)
        alone[name] = fixed_share(table(codes[name][0], size))
    for a, b in itertools.combinations(list(codes), 2):
        if clock() - start > budget:
            return None, True
        if alone[a] >= 1.0 or alone[b] >= 1.0:
            continue
        (ca, sa), (cb, sb) = codes[a], codes[b]
        share = fixed_share(table(ca * sb + cb, sa * sb))
        if share >= _PAIRED_SHARE:
            return PairedTarget(*sorted((a, b)), share), False
    return None, False


def product_target(
    df: pd.DataFrame,
    columns: list[ColumnProfile],
    target: str,
    *,
    time_budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[ProductTarget], bool]:
    """``(found, cut)``: at most ``_PRODUCT_MAX`` pairs of number columns whose product or ratio
    the number ``target`` nearly is, up to a fixed multiple (see ``_PRODUCT_SHARE``), the closest
    first, and whether the search was cut short by ``time_budget`` seconds (``_PRODUCT_SECS``;
    nothing is found then). On at most ``_PRODUCT_ROWS`` rows with the target above 0, the
    ``_PRODUCT_TOP`` number columns most correlated with it in logarithms are paired; a column that
    is such a multiple of the target alone is left to the other checks. A pair needs
    ``_PRODUCT_MIN_ROWS`` rows with both above 0 that differ in the three values, however few of
    the rows hold them."""
    start = clock()
    budget = _PRODUCT_SECS if time_budget is None else time_budget

    def late() -> bool:
        return clock() - start > budget

    def close(r: np.ndarray) -> float:
        return float((np.abs(r - np.median(r)) < _PRODUCT_TOLERANCE).mean())

    def differ(*values: np.ndarray) -> bool:
        """Whether the rows hold ``_PRODUCT_MIN_ROWS`` different combinations of the values."""
        return len(np.unique(np.column_stack(values), axis=0)) >= _PRODUCT_MIN_ROWS

    def apart(ly: np.ndarray, la: np.ndarray, lb: np.ndarray) -> bool:
        """Whether neither a constant nor one column alone (or its inverse) is such a multiple
        of the target on these rows (on at most ``_PRODUCT_NARROW`` of them): a target that is
        fixed where two proportional columns are recorded is their ratio, and two trending
        series with a third that hardly moves are close to any ratio of them."""
        alone = (ly, ly - la, ly + la, ly - lb, ly + lb)
        return max(close(r) for r in alone) <= _PRODUCT_NARROW

    def logs(values: np.ndarray) -> np.ndarray:
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.log(np.where(values > 0, values, np.nan))

    kinds = {c.name: c.kind for c in columns}
    if kinds.get(target) != "numeric" or not _is_plain_numeric(df[target].dtype):
        return [], False
    y = _as_float(df[target])
    rows = np.flatnonzero(np.isfinite(y) & (y > 0))
    if len(rows) > _PRODUCT_ROWS:
        rows = np.sort(np.random.default_rng(0).choice(rows, _PRODUCT_ROWS, replace=False))
    log_y = np.log(y[rows])
    if len(np.unique(log_y)) <= _PRODUCT_MIN_VALUES or close(log_y) > _PRODUCT_NARROW:
        return [], False
    work = df.iloc[rows]
    ranked = []
    for c in columns:
        if late():
            return [], True
        if c.name == target or c.kind != "numeric" or not _is_plain_numeric(df[c.name].dtype):
            continue
        log_x = logs(_as_float(work[c.name]))
        both = np.isfinite(log_x)
        if both.sum() < _PRODUCT_MIN_ROWS or not log_x[both].std() > 0:
            continue
        if close(log_y[both] - log_x[both]) >= _PRODUCT_SHARE:
            continue  # a multiple of the target alone
        link = abs(np.corrcoef(log_x[both], log_y[both])[0, 1])
        if np.isfinite(link):
            ranked.append((link, c.name, log_x))
    ranked.sort(key=lambda c: -c[0])
    found = []
    for (_, a, log_a), (_, b, log_b) in itertools.combinations(ranked[:_PRODUCT_TOP], 2):
        if late():
            return [], True
        both = np.isfinite(log_a) & np.isfinite(log_b)
        if both.sum() < _PRODUCT_MIN_ROWS:
            continue
        ly, la, lb = log_y[both], log_a[both], log_b[both]
        for first, second, op, r in (
            (a, b, "*", ly - la - lb),
            (a, b, "/", ly - la + lb),
            (b, a, "/", ly - lb + la),
        ):
            share = close(r)
            if share >= _PRODUCT_SHARE and differ(ly, la, lb) and apart(ly, la, lb):
                found.append(ProductTarget(first, second, op, share, int(both.sum())))
    found.sort(key=lambda f: -f.share)
    return found[:_PRODUCT_MAX], False


def _step(values: np.ndarray) -> float:
    """The rounding of the values as recorded: 10**-k for the fewest decimals k (up to 6) that hold
    them all, 0 when none do."""
    for k in range(7):
        scaled = values * 10.0**k
        if np.all(np.abs(scaled - np.round(scaled)) <= 1e-6 * np.maximum(1.0, np.abs(scaled))):
            return 10.0**-k
    return 0.0


def sum_target(
    df: pd.DataFrame,
    columns: list[ColumnProfile],
    target: str,
    *,
    time_budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[ProductTarget], bool]:
    """``(found, cut)``: at most ``_PRODUCT_MAX`` pairs of number columns whose sum or difference
    the number ``target`` is, plus a fixed number (see ``_SUM_SHARE``), the closest first, and
    whether the search was cut short by ``time_budget`` seconds (``_PRODUCT_SECS``; nothing is
    found then). On at most ``_SUM_ROWS`` rows with the target."""
    start = clock()
    budget = _PRODUCT_SECS if time_budget is None else time_budget
    kinds = {c.name: c.kind for c in columns}
    if kinds.get(target) != "numeric" or not _is_plain_numeric(df[target].dtype):
        return [], False
    y_all = _as_float(df[target])
    rows = np.flatnonzero(np.isfinite(y_all))
    if len(rows) > _SUM_ROWS:
        rows = np.sort(np.random.default_rng(0).choice(rows, _SUM_ROWS, replace=False))
    y = y_all[rows]
    if len(np.unique(y)) <= _PRODUCT_MIN_VALUES or not y.std() > 0:
        return [], False

    def close(r: np.ndarray, tolerance: float) -> float:
        return float((np.abs(r - np.median(r)) <= tolerance).mean())

    names, values = [], []
    for c in columns:
        if c.name == target or c.kind != "numeric" or not _is_plain_numeric(df[c.name].dtype):
            continue
        x = _as_float(df[c.name])[rows]
        if np.isfinite(x).sum() >= _PRODUCT_MIN_ROWS and np.nanstd(x) > 0:
            names.append(c.name)
            values.append(x)
        if len(names) == _SUM_COLUMNS:
            break
    found, seen = [], set()
    if not values:
        return [], False
    # every second column against one first column at once: the correlation of the target less
    # the first with each, on the rows where the three are known (empty values weigh nothing)
    held = np.isfinite(np.column_stack(values))
    filled = np.where(held, np.column_stack(values), 0.0)
    for i, a in enumerate(values):
        if clock() - start > budget:
            return [], True
        rest = np.where(np.isfinite(a), y - a, 0.0)
        w = held * np.isfinite(a)[:, None]  # rows where the first and each second are known
        n = w.sum(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            mean_r, mean_b = (w * rest[:, None]).sum(0) / n, (w * filled).sum(0) / n
            cov = (w * rest[:, None] * filled).sum(0) / n - mean_r * mean_b
            var_r = (w * rest[:, None] ** 2).sum(0) / n - mean_r**2
            var_b = (w * filled**2).sum(0) / n - mean_b**2
            links = cov / np.sqrt(var_r * var_b)
        for j in np.flatnonzero((np.abs(links) > _SUM_LINK) & (n >= _PRODUCT_MIN_ROWS)):
            if j == i:
                continue
            b = values[j]
            both = np.isfinite(a) & np.isfinite(b)
            rest_j, second = y[both] - a[both], b[both]
            if not (rest_j.std() > 0 and second.std() > 0):
                continue
            link = np.corrcoef(rest_j, second)[0, 1]  # exactly, on these rows
            if not abs(link) > _SUM_LINK:
                continue
            op = "+" if link > 0 else "-"
            key = (op, frozenset((names[i], names[j]))) if op == "+" else (op, names[i], names[j])
            if key in seen:
                continue
            # on the target's scale, with room for the rounding of the three values as recorded
            rounding = max(_step(y[both]), _step(a[both]), _step(second))
            tolerance = _SUM_TOLERANCE * float(y[both].std()) + 1.5 * rounding
            share = close(rest_j - second if op == "+" else rest_j + second, tolerance)
            if share < _SUM_SHARE:
                continue
            if max(close(v, tolerance) for v in (y[both], rest_j, y[both] - second)) > (
                _PRODUCT_NARROW
            ):
                continue
            combinations = pd.DataFrame({"a": a[both], "b": second}).drop_duplicates()
            if len(combinations) >= _PRODUCT_MIN_ROWS:
                seen.add(key)
                found.append(ProductTarget(names[i], names[j], op, share, int(both.sum())))
    found.sort(key=lambda f: -f.share)
    return found[:_PRODUCT_MAX], False


def leak_check(
    df: pd.DataFrame,
    columns: list[ColumnProfile],
    target: str,
    *,
    time_budget: float = 3.0,
    max_rows: int = 10_000,
    min_rows: int = 200,
    clock: Callable[[], float] = time.monotonic,
    derived: bool = True,
) -> LeakCheck:
    """Columns of ``df`` (profiled as ``columns``) that may reveal ``target``.

    The checks on the values run first: identical values, a value that determines the target,
    and a Pearson correlation of at least 0.99. Every other non-constant column then gets
    ``single_column_score`` on a deterministic sample of at most ``max_rows`` rows with a
    target (no score below ``min_rows``), and ``flag_scores`` picks the suspects. Columns are
    scored in profile order until ``time_budget`` seconds have passed; ``partial`` is then
    true. Each column is listed at most once, with its first reason. With ``derived`` the
    result also holds what ``derived_target``, ``paired_target``, ``product_target`` and
    ``sum_target`` find (a training run does not look)."""
    start = clock()
    suspects = _value_suspects(df, columns, target)
    listed = {s.column for s in suspects}
    todo = [
        c for c in columns if c.name not in listed and c.name != target and c.kind != "constant"
    ]
    rows = np.flatnonzero(df[target].notna().to_numpy())
    if len(rows) > max_rows:
        rows = np.sort(np.random.default_rng(0).choice(rows, max_rows, replace=False))
    partial = False
    if todo and len(rows) >= min_rows:
        t = df[target].iloc[rows]
        task = infer_task(t)
        scores, kinds = {}, {}
        for col in todo:
            if clock() - start > time_budget:
                partial = True
                break
            score = single_column_score(df[col.name].iloc[rows], col.kind, t, task)
            if score is not None:
                scores[col.name], kinds[col.name] = score, col.kind
        for name in flag_scores(scores, task):
            reason = ORDERED_BY_TARGET if kinds[name] in ("id", "datetime") else PREDICTS_ALONE
            suspects.append(LeakSuspect(name, reason, scores[name]))
    suspects.sort(key=lambda s: (-s.score, s.column))
    found, cut = derived_target(df, columns, target) if derived else (None, False)
    paired, paired_cut = paired_target(df, columns, target) if derived else (None, False)
    products, products_cut = product_target(df, columns, target) if derived else ([], False)
    sums, sums_cut = sum_target(df, columns, target) if derived else ([], False)
    products, products_cut = products + sums, products_cut or sums_cut
    return LeakCheck(suspects, partial, found, cut, paired, paired_cut, products, products_cut)


def training_leak_suspects(
    X: pd.DataFrame,
    y: pd.Series,
    *,
    columns: list[str] | None = None,
    time_budget: float = 3.0,
    max_rows: int = 10_000,
    clock: Callable[[], float] = time.monotonic,
) -> list[LeakSuspect]:
    """The columns of the features ``X`` that may reveal the target ``y`` (same rows), for a
    training run: ``leak_check`` on a deterministic sample of at most ``max_rows`` rows, of the
    ``columns`` given (all by default; picked after the sample, which is cheaper). Profiling the
    columns takes up to half of ``time_budget`` seconds (the columns not reached are not
    checked), the check the rest."""
    start = clock()
    if len(X) > max_rows:
        rows = np.sort(np.random.default_rng(0).choice(len(X), max_rows, replace=False))
        X, y = X.iloc[rows], y.iloc[rows]
    if columns is not None:
        X = X[columns]
    target = "target"
    while target in X.columns:
        target += "_"
    work = pd.concat([X.reset_index(drop=True), y.reset_index(drop=True).rename(target)], axis=1)
    profiles = []
    for name in X.columns:
        if clock() - start > time_budget / 2:
            break
        profiles.append(_profile_column(name, work[name]))
    check = leak_check(
        work, profiles, target, time_budget=time_budget - (clock() - start), derived=False
    )
    return check.suspects


def leak_suspects(df: pd.DataFrame, columns: list[ColumnProfile], target: str) -> list[LeakSuspect]:
    """``leak_check(...).suspects`` with the default budget."""
    return leak_check(df, columns, target).suspects


def profile_dataset(
    df: pd.DataFrame, target: str | None = None, *, sample_rows: int = 200_000, derived: bool = True
) -> DatasetProfile:
    """Profile ``df``; frames above ``sample_rows`` rows are sampled deterministically. With
    ``derived`` False the leak check does not look for a target computed from columns."""
    if target is not None and target not in df.columns:
        raise ValueError(f"target column '{target}' not found")
    work = df.sample(sample_rows, random_state=0) if len(df) > sample_rows else df
    columns = [_profile_column(name, work[name]) for name in work.columns]
    check = (
        leak_check(work, columns, target, derived=derived)
        if target is not None
        else LeakCheck([], False)
    )
    return DatasetProfile(
        n_rows=len(df),
        n_cols=df.shape[1],
        columns=columns,
        correlations=_correlations(work, columns),
        leak_suspects=check.suspects,
        leak_partial=check.partial,
        derived=check.derived,
        derived_cut=check.derived_cut,
        paired=check.paired,
        paired_cut=check.paired_cut,
        products=check.products,
        products_cut=check.products_cut,
    )
