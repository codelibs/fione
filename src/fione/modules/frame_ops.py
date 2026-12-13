"""The built-in frame operations, on pandas.

Each takes one frame (``cbind``, ``concat``, ``join`` and ``rbind`` a second one through
``other_dataset_id``) and returns one frame. Column lists are JSON arrays of names.
"""

import operator
import re

import numpy as np
import pandas as pd
from pandas.api.indexers import BaseIndexer
from pandas.errors import OutOfBoundsDatetime

from fione.data.frames import ID_WORD
from fione.modules import registry
from fione.modules.expression import evaluate
from fione.modules.registry import (
    Module,
    ModuleContext,
    ModuleError,
    ModuleOutput,
    check_cells,
    numeric_matrix,
    pick_columns,
    register,
    require_column,
)
from fione.modules.text_ops import text_column, token_params, with_mode, word_splitter
from fione.projects.ingest import unique_names

_NAMES = {"type": "array", "items": {"type": "string"}, "maxItems": 1000, "default": []}
_NAME = {"type": "string", "maxLength": 1000}
_COLUMN = {**_NAME, "column_of": "dataset"}  # a text that names a column
_COLUMNS = {**_NAMES, "column_of": "dataset"}
_OTHER_COLUMNS = {**_NAMES, "column_of": "other_dataset"}
_OTHER = {"type": "integer", "minimum": 1}
_CONDITIONS = {
    "type": "string",
    "maxLength": 1000,
    "default": "",
    "description": (
        "terms such as column == value (== != < <= > >=, a space on each side) or column is"
        " empty / is not empty, joined by & (first) and |; a value with spaces, & or | in quotes:"
        ' country == "Trinidad & Tobago"'
    ),
}
_COMPARE = {
    "==": operator.eq,
    "!=": operator.ne,
    "<=": operator.le,
    ">=": operator.ge,
    "<": operator.lt,
    ">": operator.gt,
}
_CONDITION = re.compile(r"(?P<column>.+?) (?P<op>==|!=|<=|>=|<|>) (?P<value>.*)")
# a value in double or single quotes, right after an operator: taken as written, & and | too
_QUOTED = re.compile(r"(?:==|!=|<=|>=|<|>) ([\"'])")
_HELD = re.compile("\x00(\\d+)\x00")  # a quoted value set aside while the text is split
_EMPTINESS = re.compile(r"(?P<column>.+) is (?P<no>not )?empty")
# The stop words of tokenize.
STOP_WORDS = frozenset(
    "ax i you edu s t m subject can lines re what there all we one the a an of or in for by on"
    " but is not with as was if they are this and it have from at my be that to com org like"
    " likes so".split()
)


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


def _op(module_id: str, name: str, properties: dict, required: tuple[str, ...], run) -> None:
    def wrapped(df, params, ctx):
        out = run(df, params, ctx)
        return out if isinstance(out, ModuleOutput) else ModuleOutput(out)

    register(Module(module_id, name, "frame", _schema(properties, required), wrapped))


def _other(ctx: ModuleContext) -> pd.DataFrame:
    if ctx.other is None:
        raise ModuleError("this module needs a second dataset (other_dataset_id)")
    return ctx.other


def _side_by_side(df: pd.DataFrame, other: pd.DataFrame) -> pd.DataFrame:
    if len(df) != len(other):
        raise ModuleError(
            f"the datasets must have the same number of rows ({len(df)} and {len(other)})"
        )
    check_cells(len(df), len(df.columns) + len(other.columns))
    both = pd.concat([df.reset_index(drop=True), other.reset_index(drop=True)], axis=1)
    return both.set_axis(unique_names([str(c) for c in both.columns]), axis=1)


def _stacked(df: pd.DataFrame, other: pd.DataFrame) -> pd.DataFrame:
    check_cells(len(df) + len(other), len(df.columns.union(other.columns)))
    return pd.concat([df, other], ignore_index=True)


def cbind(df, params, ctx):
    return _side_by_side(df, _other(ctx))


def rbind(df, params, ctx):
    other = _other(ctx)
    if set(df.columns) != set(other.columns):
        raise ModuleError("the datasets must have the same columns")
    return _stacked(df, other[list(df.columns)])


def concat(df, params, ctx):
    other = _other(ctx)
    if params["axis"] == 1:
        return _side_by_side(df, other)
    return ModuleOutput(_stacked(df, other), notes=_one_side_notes(df, other))


_COLUMNS_NAMED = 10  # columns of one side only that a note names, per side


def _one_side_notes(df: pd.DataFrame, other: pd.DataFrame) -> tuple[dict, ...]:
    """What to tell about the columns only one of two stacked datasets has: the other's rows leave
    them empty, so the same quantity under two names (a column renamed between files) ends up
    split over two half-empty columns."""
    mine = [str(c) for c in df.columns if c not in other.columns]
    theirs = [str(c) for c in other.columns if c not in df.columns]
    if not mine and not theirs:
        return ()

    def listed(names: list[str]) -> str:
        more = len(names) - _COLUMNS_NAMED
        return ", ".join(names[:_COLUMNS_NAMED]) + (f" and {more} more" if more > 0 else "")

    sides = [f"only this dataset has {listed(mine)}"] if mine else []
    sides += [f"only the other dataset has {listed(theirs)}"] if theirs else []
    count = len(mine) + len(theirs)
    note = (
        f"{count} {'column is' if count == 1 else 'columns are'} filled on one side only"
        f" ({'; '.join(sides)}); the other side's rows leave "
        f"{'it' if count == 1 else 'them'} empty. If two columns hold the same thing under"
        " different names, give them one name with Rename columns before stacking."
    )
    return (
        {
            "message": note,
            "kind": "concat_one_side",
            "columns_this": mine[:_COLUMNS_NAMED],
            "columns_other": theirs[:_COLUMNS_NAMED],
            "columns_one_side": count,
        },
    )


_SUMMARIES = ("mean", "min", "max", "sum", "std", "last", "counts")
_SUMMARY_DEFAULT = "mean,min,max,sum,counts"
# A text column of at most this many values is counted per value by the summary's "counts" (on
# a table of network events, 386 log kinds counted per incident took a log loss from 0.561 to
# 0.506); of one of more values, this many are counted: those found with the most keys, of the
# values found with at least two (of a column of thousands of values, the 500 took a log
# loss 4% lower, about what counting every value gives a linear model).
_COUNT_VALUES = 500
# A text column with one value for at least this share of the keys that have a value is taken as
# the key's own value, given by the summary as it is
_ONE_VALUE = 0.99
_JOIN_KEY = "\0join_key"  # a name no column has
_AS_OF = "\0as_of"  # the pair of a key and a time, in a join of the rows from before a time
_JOIN_MATCH = "\0join_match"


def _summary_stats(text: str) -> list[str]:
    """The statistics named in a comma-separated list, without repeats."""
    stats = [part.strip() for part in text.split(",") if part.strip()]
    unknown = [stat for stat in stats if stat not in _SUMMARIES]
    if unknown or not stats:
        raise ModuleError(f"stats must name one or more of {', '.join(_SUMMARIES)}")
    return list(dict.fromkeys(stats))


def _is_text(column: pd.Series) -> bool:
    """Whether the column holds text (or categories), not numbers or dates."""
    return (
        pd.api.types.is_object_dtype(column)
        or pd.api.types.is_string_dtype(column)
        or isinstance(column.dtype, pd.CategoricalDtype)
    )


def _most_found(other: pd.DataFrame, keys: list[str], column: str) -> np.ndarray:
    """The ``_COUNT_VALUES`` values of the column found with the most keys, of those found with at
    least two; of values found with as many keys, the first as text."""
    pairs = other[[*keys, column]].dropna().drop_duplicates()
    found = pairs.groupby(column, observed=True).size()
    found = found[found >= 2]
    order = pd.DataFrame(
        {"n": found.to_numpy(), "text": found.index.astype(str)}, index=found.index
    )
    order = order.sort_values(["n", "text"], ascending=[False, True], kind="stable")
    return order.index[:_COUNT_VALUES].to_numpy()


def _summary(
    other: pd.DataFrame,
    keys: list[str],
    stats: list[str],
    shared: bool = False,
    source: tuple[pd.DataFrame, list[str]] | None = None,
) -> pd.DataFrame:
    """One row per value of ``keys``: the number of rows, and per column the statistics ``stats``
    of a number, or the number of different values of anything else. ``last`` is the last value
    that is not empty, in the order of the rows. ``counts`` adds, for a column that is not a
    number and has at most ``_COUNT_VALUES`` values, the number of rows with each value, named
    like ``kind_a``.

    With ``shared``, ``other`` is one table for every dataset summarized from it (a join's other
    dataset), so the columns may follow from its values: ``counts`` also counts a column of more
    values, its ``_COUNT_VALUES`` found with the most keys, of those found with at least two (a
    value only one key has tells nothing of the others); a whole number named like an id
    (``product_id``) is summarized as a text column is, not as a number (its mean or largest value
    means nothing); and a text column that holds one value for almost every key (``_ONE_VALUE``,
    such as a table that repeats a few of its rows) also gives that value, the most frequent one
    of a key that has several, under the column's own name.

    ``source``, a table and its key columns, decides which of those columns there are when
    ``other`` holds only some of its rows (``join`` with a time): a value none of them holds is
    still counted, as none."""
    others = [c for c in other.columns if c not in keys]
    ids = [
        c
        for c in others
        if shared and pd.api.types.is_integer_dtype(other[c]) and ID_WORD.search(str(c))
    ]
    numeric = [c for c in others if pd.api.types.is_numeric_dtype(other[c]) and c not in ids]
    rest = [c for c in others if c not in numeric]
    # a date is not counted per value
    texts = [c for c in rest if c in ids or _is_text(other[c])]
    table, table_keys = source or (other, keys)
    counted = {}
    if "counts" in stats:
        for c in texts:
            values = table[c].dropna().unique()
            if len(values) > _COUNT_VALUES:
                values = _most_found(table, table_keys, c) if shared else []
            if len(values):
                counted[c] = values
    stats = [s for s in stats if s != "counts"]
    groups = other.groupby(keys)
    different = groups[rest].nunique() if rest else pd.DataFrame()
    held = table.groupby(table_keys)[texts].nunique() if source and texts else different
    single = [
        c
        for c in texts
        if shared and (n := held[c][held[c] > 0]).size and (n == 1).mean() >= _ONE_VALUE
    ]
    width = (
        1 + len(numeric) * len(stats) + len(rest) + len(single) + sum(map(len, counted.values()))
    )
    check_cells(len(different) if rest else len(other[keys].drop_duplicates()), width)
    parts = [groups.size().rename("rows").to_frame()]
    if numeric and stats:
        summary = groups[numeric].agg(stats)
        summary.columns = [f"{column}_{how}" for column, how in summary.columns]
        parts.append(summary)
    for c in single:
        found = other.groupby([*keys, c], observed=True).size().rename("\0n").reset_index()
        found = found.sort_values("\0n", ascending=False, kind="stable").drop_duplicates(keys)
        parts.append(found.set_index(keys)[[c]].reindex(parts[0].index))
    if rest:
        parts.append(different.add_suffix("_nunique"))
    for c, values in counted.items():
        rows = other.loc[other[c].isin(values), [*keys, c]]
        counts = rows.groupby([*keys, c], observed=True).size().unstack(fill_value=0)
        # a key whose rows all leave the column empty has none of each value
        counts = counts.reindex(parts[0].index, fill_value=0)
        if source:
            counts = counts.reindex(columns=sorted(values, key=str), fill_value=0)
        counts.columns = [f"{c}_{v}" for v in counts.columns]
        parts.append(counts)
    summary = pd.concat(parts, axis=1)
    # a summary column never takes a key's name (a key called "rows" is possible)
    names = unique_names([str(k) for k in keys] + [str(c) for c in summary.columns])
    summary.columns = names[len(keys) :]
    return summary.reset_index()


def _as_text(s: pd.Series) -> pd.Series:
    """The values as text, a whole number the same whether it is stored as float or integer."""
    if pd.api.types.is_float_dtype(s.dtype) and (s.dropna() == s.dropna().round()).all():
        s = s.astype("Int64")
    return s.astype(str).where(s.notna())


def _key_columns(frame: pd.DataFrame, params: dict, one: str, many: str) -> list[str]:
    """The key columns named by ``one`` (a column) or ``many`` (several that identify a row
    together), which are not both given."""
    if params[one] and params[many]:
        raise ModuleError(f"give '{one}' or '{many}', not both")
    names = params[many] or ([params[one]] if params[one] else [])
    if len(set(names)) != len(names):
        raise ModuleError(f"'{many}' names a column twice")
    return [require_column(frame, name) for name in names]


def join(df, params, ctx):
    """Add the columns of the other dataset to the rows with the same key (a left join: every
    row stays, with missing values where the other dataset has no such key). The key is one
    column (``key``) or several that identify a row together (``keys``); a row with a missing
    part matches nothing. The rows of the other dataset must each have a different key, unless
    ``summarize`` replaces them by one row per key (the number of rows, and of each number the
    statistics named by ``stats``: the mean, minimum, maximum and sum unless others are named, from
    mean, min, max, sum, std and last; and ``counts``, named by default, the rows with each value
    of a text column, of the ``_COUNT_VALUES`` found with the most keys when it has more, left out
    with a note when they would take the result over the cell cap). A whole number named like an
    id is summarized as a text column is, and a text column with one value for almost every key
    also gives that value (``_summary`` with ``shared``: the other dataset is one table for every
    dataset joined to it). With ``columns``, only those columns of the other dataset are added or
    summarized.

    With ``time`` (a column of this dataset) and ``other_time`` (of the other), which need
    ``summarize``, each row gets the summary of the rows of its key from before its own time, and
    with ``span`` from no further back than that (``_join_before``)."""
    other = _other(ctx)
    keys = _key_columns(df, params, "key", "keys")
    if not keys:
        raise ModuleError("name the key column ('key') or the key columns ('keys')")
    if params["other_key"] or params["other_keys"]:
        other_keys = _key_columns(other, params, "other_key", "other_keys")
    else:
        other_keys = _key_columns(other, params, "key", "keys")
    if len(keys) != len(other_keys):
        raise ModuleError("the key and the other key must name the same number of columns")
    when = None
    if params["time"] or params["other_time"] or params["span"]:
        if not (params["time"] and params["other_time"]):
            raise ModuleError(
                "a cutoff by time needs 'time' (a column of this dataset) and 'other_time' (a "
                "column of the other dataset)"
            )
        if not params["summarize"]:
            raise ModuleError(
                "a cutoff by time needs 'summarize': each row gets a summary of the earlier rows"
            )
        then = require_column(other, params["other_time"])
        when = other[then]
        if then not in other_keys:  # it dates the rows, it is not summarized
            other = other.drop(columns=then)
        params = {**params, "columns": [c for c in params["columns"] if c != then]}
    if params["columns"]:  # only these columns are added (and summarized)
        unknown = [c for c in params["columns"] if c not in other.columns]
        if unknown:
            raise ModuleError(f"unknown columns of the other dataset: {unknown}")
        other = other[[*other_keys, *[c for c in params["columns"] if c not in other_keys]]]
    if when is not None:
        return _join_before(df, other, when, keys, other_keys, params)
    counts_left_out = False
    if params["summarize"]:
        stats = _summary_stats(params["stats"])
        other, counts_left_out = _summary_within(df, other, other_keys, stats, shared=True)
    elif other[other_keys].dropna().duplicated().any():
        raise ModuleError(
            f"the values of {', '.join(repr(k) for k in other_keys)} repeat in the other "
            "dataset; summarize it by that column, or the rows would multiply"
        )
    added = [c for c in other.columns if c not in other_keys]
    names = unique_names([str(c) for c in df.columns] + [str(c) for c in added])[len(df.columns) :]
    parts = [f"{_JOIN_KEY}{i}" for i in range(len(keys))]
    right = other[[*other_keys, *added]].set_axis([*parts, *names], axis=1)
    right = right.dropna(subset=parts)  # a missing part matches nothing
    left = df.assign(**{part: df[key] for part, key in zip(parts, keys, strict=True)})
    for part in parts:
        if pd.api.types.is_numeric_dtype(left[part]) != pd.api.types.is_numeric_dtype(
            right[part]
        ):  # 7 and "7" are the same key
            left[part] = _as_text(left[part])
            right = right.assign(**{part: _as_text(right[part])})
    cells = len(df) * (len(df.columns) + len(added))
    if cells > registry.MAX_OUTPUT_CELLS:
        raise ModuleError(
            f"the result has {cells} cells ({len(df)} rows x {len(df.columns)} columns of this"
            f" dataset + {len(added)} new columns); at most {registry.MAX_OUTPUT_CELLS} cells"
            " are allowed. Keep fewer columns first: slice this dataset to its key columns (Slice"
            " columns module) and join the result onward, or add fewer columns from the other"
            " dataset (name them in 'columns', or take fewer 'stats' when summarizing)"
        )
    try:
        merged = left.merge(right, how="left", on=parts, indicator=_JOIN_MATCH)
    except ValueError as e:
        raise ModuleError(f"the keys cannot be compared: {e}") from None
    unmatched = (merged.pop(_JOIN_MATCH) == "left_only").to_numpy()
    listings = _unmatched_keys(
        merged.loc[unmatched, parts].set_axis(keys, axis=1), right[parts].set_axis(keys, axis=1)
    )
    notes = _join_notes(int(unmatched.sum()), len(merged), listings)
    if counts_left_out:
        notes += (_COUNTS_LEFT_OUT,)
    return ModuleOutput(merged.drop(columns=parts), notes=notes)


def _join_before(
    df: pd.DataFrame,
    other: pd.DataFrame,
    when: pd.Series,
    keys: list[str],
    other_keys: list[str],
    params: dict,
) -> ModuleOutput:
    """``join`` with a time: each row of ``df`` gets the summary of the rows of ``other`` with
    its key whose ``when`` is earlier than the row's ``time`` (one of the same time is not), and
    not more than ``span`` earlier when that is given (days between dates, else the numbers'
    own units). The columns are those of the whole of ``other``, whichever rows are asked
    about."""
    time, span = require_column(df, params["time"]), params["span"]
    asked = _order_values(df[time], time)
    then = _order_values(when, params["other_time"])
    if _is_date(asked) != _is_date(then):
        raise ModuleError("'time' and 'other_time' must both hold dates or both hold numbers")
    asked, then = _time_numbers(asked), _time_numbers(then)

    parts = [f"{_JOIN_KEY}{i}" for i in range(len(keys))]
    left = df[keys].set_axis(parts, axis=1).reset_index(drop=True)
    right = other[other_keys].set_axis(parts, axis=1).reset_index(drop=True)
    for part in parts:  # 7 and "7" are the same key, as in a join without a time
        if pd.api.types.is_numeric_dtype(left[part]) != pd.api.types.is_numeric_dtype(right[part]):
            left[part], right[part] = _as_text(left[part]), _as_text(right[part])
    both = pd.concat([right, left], ignore_index=True)
    code = both.groupby(parts, sort=False, observed=True).ngroup().fillna(-1).to_numpy("int64")
    right_code, left_code = code[: len(right)], code[len(right) :]

    # the dated rows of the other dataset, sorted by key and time (ties keep their order)
    dated = np.flatnonzero((right_code >= 0) & ~np.isnan(then))
    dated = dated[np.lexsort((then[dated], right_code[dated]))]
    usable = (left_code >= 0) & ~np.isnan(asked)
    pairs, pair_of = np.unique(
        np.column_stack([left_code[usable], asked[usable]]), axis=0, return_inverse=True
    )
    codes, times = pairs[:, 0].astype("int64"), pairs[:, 1]
    since = times - span * (1 + 1e-12)
    ranked = np.unique(np.concatenate([then[dated], times, since]))
    width = len(ranked) + 1

    def at(key, value):
        return key * width + np.searchsorted(ranked, value)

    rows = at(right_code[dated], then[dated])
    end = np.searchsorted(rows, at(codes, times), side="left")
    start = np.searchsorted(rows, at(codes, since) if span else codes * width, side="left")
    lengths = end - start
    total = int(lengths.sum())
    if total * (len(other.columns) + 1) > registry.MAX_OUTPUT_CELLS:
        raise ModuleError(
            f"the rows have {total} earlier rows to summarize between them, over the cell limit; "
            "name a shorter 'span' or fewer 'columns' of the other dataset"
        )
    taken = np.repeat(start - (np.cumsum(lengths) - lengths), lengths) + np.arange(total)
    earlier = other.iloc[dated[taken]].drop(columns=other_keys).reset_index(drop=True)
    earlier[_AS_OF] = np.repeat(np.arange(len(pairs)), lengths)

    summary, counts_left_out = _summary_within(
        df,
        earlier,
        [_AS_OF],
        _summary_stats(params["stats"]),
        shared=True,
        source=(other, other_keys),
    )
    pair = np.full(len(df), -1)
    pair[usable] = pair_of.ravel()
    added = summary.set_index(_AS_OF).reindex(pair).reset_index(drop=True)
    added.columns = unique_names([str(c) for c in df.columns] + list(added.columns))[
        len(df.columns) :
    ]
    cells = len(df) * (len(df.columns) + added.shape[1])
    if cells > registry.MAX_OUTPUT_CELLS:
        raise ModuleError(
            f"the result has {cells} cells; at most {registry.MAX_OUTPUT_CELLS} cells are "
            "allowed. Name fewer 'columns' of the other dataset or take fewer 'stats'"
        )
    out = pd.concat([df.reset_index(drop=True), added], axis=1)

    unmatched = (left_code < 0) | ~np.isin(left_code, right_code[right_code >= 0])
    listings = _unmatched_keys(
        left.loc[unmatched].set_axis(keys, axis=1), right.set_axis(keys, axis=1)
    )
    notes = _join_notes(int(unmatched.sum()), len(df), listings)
    found = np.zeros(len(df), dtype=bool)
    found[usable] = lengths[pair_of.ravel()] > 0
    if none := int((~unmatched & ~found).sum()):
        notes += (
            {
                "message": f"{none} of {len(df)} rows ({none / len(df):.1%}) have their key in "
                "the other dataset but no row from before their time; their new columns are empty.",
                "kind": "join_no_earlier",
                "rows": none,
            },
        )
    if counts_left_out:
        notes += (_COUNTS_LEFT_OUT,)
    return ModuleOutput(out, notes=notes)


_COUNTS_LEFT_OUT = {
    "message": "the rows of each value of the text columns were not counted: with those counts "
    "the result would be over the cell limit; name fewer columns to count them. A model that "
    "learned from the counts needs them in the data it predicts on",
    "kind": "join_counts_left_out",
}


def _summary_within(
    df: pd.DataFrame,
    other: pd.DataFrame,
    keys: list[str],
    stats: list[str],
    shared: bool = False,
    source: tuple[pd.DataFrame, list[str]] | None = None,
) -> tuple[pd.DataFrame, bool]:
    """The summary of ``other`` by ``keys`` (``_summary``, with ``shared``), and whether the
    counts per value were left out because with them the summary or the joined result would be
    over the cell cap."""
    plain = [s for s in stats if s != "counts"]
    if len(plain) < len(stats):
        try:
            summary = _summary(other, keys, stats, shared, source)
        except ModuleError:
            summary = None
        if (
            summary is not None
            and len(df) * (len(df.columns) + summary.shape[1] - len(keys))
            <= registry.MAX_OUTPUT_CELLS
        ):
            return summary, False
        return _summary(other, keys, plain, shared, source), True
    return _summary(other, keys, plain, shared, source), False


def group(df, params, ctx):
    """One row per value of the key column (``key``), or per combination of the key columns
    (``keys``): each column named in ``keep`` keeps its first value under its own name (one
    that holds one value on the rows of each key, such as a gauge's total), and the others get
    the summary a summarizing join adds: the number of rows, the statistics ``stats`` of each
    number (the mean, minimum, maximum and sum unless others are named) and of any other column
    its number of different values (and with ``counts`` the rows with each value). With
    ``columns``, only those columns are summarized. Rows with an empty key are left out. The
    columns follow from the parameters and the columns' names and types, so the rows to predict,
    summarized the same way without the column to predict in ``keep``, get the same columns
    (``counts`` excepted: its columns follow the values)."""
    keys = _key_columns(df, params, "key", "keys")
    if not keys:
        raise ModuleError("name the key column ('key') or the key columns ('keys')")
    named = [*params["keep"], *params["columns"]]
    unknown = [c for c in named if c not in df.columns]
    if unknown:
        raise ModuleError(f"unknown columns: {unknown}")
    keep = [c for c in dict.fromkeys(params["keep"]) if c not in keys]
    rest = params["columns"] or [c for c in df.columns if c not in keys and c not in keep]
    rest = [c for c in dict.fromkeys(rest) if c not in keys and c not in keep]
    empty = int(df[keys].isna().any(axis=1).sum())
    df = df.dropna(subset=keys)
    stats = _summary_stats(params["stats"])
    summary, counts_left_out = _summary_within(pd.DataFrame(), df[[*keys, *rest]], keys, stats)
    notes = []
    if keep:
        groups = df.groupby(keys)
        varying = [c for c in keep if (groups[c].nunique() > 1).any()]
        # side by side on the keys: a kept column named like a summary column (rows) is renamed
        # below, not merged with it
        kept = groups[keep].first()
        summary = pd.concat([kept, summary.set_index(keys).reindex(kept.index)], axis=1)
        summary = summary.reset_index()
        if varying:
            notes.append(
                {
                    "message": f"{', '.join(varying)} holds more than one value on the rows of "
                    "some keys; the first value that is not empty is kept",
                    "kind": "group_keep_varies",
                    "columns": varying,
                }
            )
    summary.columns = unique_names([str(c) for c in summary.columns])
    if empty:
        notes.append(
            {
                "message": f"{empty} rows with an empty key were left out",
                "kind": "group_empty_key",
                "rows": empty,
            }
        )
    if counts_left_out:
        notes.append(_COUNTS_LEFT_OUT)
    return ModuleOutput(summary, notes=tuple(notes))


_KEYS_NAMED = 5  # values a join note names per listing, the most frequent first
_KEY_CHARS = 40  # characters of a key value shown


def _unmatched_keys(missed: pd.DataFrame, other: pd.DataFrame) -> list[dict]:
    """The keys of the rows that found no match, to name in the note: for one key column its
    values; for several, the values of each column that the other dataset's column lacks
    altogether (a name spelt another way repeats with every year, so it is found and counted
    once), or the combinations when every value exists there on its own. Each listing: the
    columns, how many different values, and the rows of the most frequent (ties in the order of
    the rows)."""
    if missed.empty:
        return []
    if len(missed.columns) > 1:
        listings = []
        for column in missed.columns:
            values = missed[column]
            absent = values.notna() & ~values.isin(other[column].dropna())
            if absent.any():
                listings.append({**_listing(missed.loc[absent, [column]]), "absent": True})
        if listings:
            return listings
    return [_listing(missed)]


def _listing(rows: pd.DataFrame) -> dict:
    counts = rows.groupby(list(rows.columns), sort=False, dropna=False).size()
    top = counts.sort_values(ascending=False, kind="stable").head(_KEYS_NAMED)
    named = [
        {"value": ", ".join(_key_text(v) for v in (key if isinstance(key, tuple) else (key,))),
         "rows": int(n)}
        for key, n in top.items()
    ]  # fmt: skip
    return {"columns": [str(c) for c in rows.columns], "values": len(counts), "named": named}


def _key_text(value) -> str:
    """A key value as the note shows it: a whole number as such, a missing one as "(empty)"."""
    if pd.isna(value):
        return "(empty)"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)[:_KEY_CHARS]


def _join_notes(missed: int, rows: int, listings: list[dict] | None = None) -> tuple[dict, ...]:
    """What to tell about the rows that found no row with their key in the other dataset, and
    which keys they have, so that a key written another way (a name spelt differently) can be
    found and fixed."""
    if not missed:
        return ()
    note = (
        f"{missed} of {rows} rows ({missed / rows:.1%}) have no row with the same key in the "
        "other dataset; their new columns are empty."
    )
    for listing in listings or []:
        named = ", ".join(f"{k['value']} ({k['rows']})" for k in listing["named"])
        more = listing["values"] - len(listing["named"])
        named += f" and {more} more" if more > 0 else ""
        if listing.get("absent"):
            lead = f"Values of '{listing['columns'][0]}' the other dataset does not have"
        else:
            lead = "Their keys"
        note += f" {lead}: {named}."
    if missed == rows:
        note += " Check that the key columns hold the same kind of values, written the same way."
    data = {"message": note, "kind": "join_unmatched", "rows_unmatched": missed, "rows": rows}
    if listings:
        data["keys"] = listings
    return (data,)


def _lags(text: str) -> list[int]:
    """The whole numbers of a comma-separated list, at least 1 each."""
    try:
        lags = [int(part) for part in text.split(",") if part.strip()]
    except ValueError:
        raise ModuleError(f"lags must be whole numbers separated by commas, got '{text}'") from None
    if not lags or min(lags) < 1:
        raise ModuleError("lags must name one or more whole numbers of at least 1")
    return list(dict.fromkeys(lags))


def _day_numbers(values, name):
    """The days since 1970-01-01 of a column of dates (or of text with year, month and day in
    that order), as whole numbers; a date with a time of day is refused, and a missing date
    stays missing."""
    stamps = registry.read_dates(values, f"time column '{name}'", "whole numbers or dates")
    if not (stamps.isna() | (stamps == stamps.dt.normalize())).all():
        raise ModuleError(f"time column '{name}' has a time of day; it must hold whole days")
    epoch = pd.Timestamp(0).as_unit(stamps.dt.unit)  # a date far from 1970 is out of range in ns
    return ((stamps - epoch) // pd.Timedelta(days=1)).astype("Int64")


def _in_steps(values, step, name):
    """The times as whole numbers of ``step`` from the earliest one: 0.0003 is 3 steps after
    0.0 for a step of 0.0001, and a Monday is 1 step after the Monday before for a step of 7
    days. A time that is not a whole number of steps from the others is refused: for whole
    numbers exactly, for others within what the floats can tell apart."""
    gap = ModuleError(
        f"time column '{name}' has times that are not a whole number of steps ({step:g}) apart"
    )
    present = values.notna().to_numpy()
    if not present.any():
        return values.astype("Int64")
    if pd.api.types.is_integer_dtype(values) and step == int(step) and step >= 1:
        whole = values.to_numpy(dtype="int64", na_value=0)
        count, left = np.divmod(whole - whole[present].min(), int(step))
        if (left[present] != 0).any():
            raise gap
        return pd.Series(count, index=values.index).where(present).astype("Int64")
    numbers = values.to_numpy(dtype="float64", na_value=np.nan)
    away = numbers - numbers[present].min()
    with np.errstate(all="ignore"):
        scaled = np.round(away / step)
    if not np.isfinite(scaled[present]).all() or scaled[present].max() > 2**53:
        raise ModuleError(
            f"time column '{name}' has too many steps ({step:g}) in it; use a larger step"
        )
    # the floats of the times are only as exact as their size: allow for that, not for more
    noise = 4 * np.spacing(np.abs(numbers[present]).max()) + step * 1e-9
    if (np.abs(away[present] - scaled[present] * step) > noise).any():
        raise gap
    return pd.Series(scaled, index=values.index).astype("Int64")


def lag(df, params, ctx):
    """Add, for each row, the value of the ``columns`` at an earlier ``time`` of the same ``by``
    group: ``column_lag1`` is the value one step of ``time`` before, ``column_lag3`` three steps
    before. ``time`` holds whole numbers (a month number, a day number) or dates (the step is
    then a day), or numbers a ``step`` apart (0.0001 for readings every 0.0001; 7 for weekly dates);
    the step is counted in them, not in rows, so a time with no row gives an empty
    value instead of the one before it. Rows of a group with the same time are first reduced to
    their ``how`` (mean or sum), so ``by`` can be coarser than a row: lagging the mean of an item
    over all shops. No row reads its own time or a later one."""
    time = require_column(df, params["time"])
    by = pick_columns(df, params["by"]) if params["by"] else []
    if time in by:
        raise ModuleError("by cannot include the time column")
    if len(set(by)) != len(by) or len(set(params["columns"])) != len(params["columns"]):
        raise ModuleError("by and columns cannot name a column twice")
    if not params["columns"]:
        raise ModuleError("name the columns to lag")
    columns = [c for c in pick_columns(df, params["columns"]) if c != time and c not in by]
    if not columns:
        raise ModuleError("the columns to lag cannot be only the time or the by columns")
    for column in columns:
        if not pd.api.types.is_numeric_dtype(df[column]):
            raise ModuleError(f"column '{column}' is not numeric")
    step = params["step"]
    if not step > 0:
        raise ModuleError("step must be above 0")
    original_time = wide = df[time]
    if not pd.api.types.is_numeric_dtype(wide) or pd.api.types.is_bool_dtype(wide):
        wide = _day_numbers(wide, time)
    elif step == 1 and not (wide.dropna() == wide.dropna().round()).all():
        raise ModuleError(
            f"time column '{time}' must hold whole numbers or dates "
            "(or set step to the gap between neighbouring times)"
        )
    if step != 1:
        wide = _in_steps(wide, step, time)
    lags = _lags(params["lags"])
    check_cells(len(df), len(df.columns) + len(columns) * len(lags))
    # a narrow integer (a byte of days) would wrap round when a lag is added: work on a wide one
    if pd.api.types.is_integer_dtype(wide):
        wide = wide.astype(
            "Int64" if isinstance(wide.dtype, pd.api.extensions.ExtensionDtype) else "int64"
        )
    df = _with_column(df, time, wide)
    keys = [*by, time]
    grouped = df.groupby(keys)[columns]
    # a group and time whose values are all missing stays empty (a sum would give 0)
    reduced = (grouped.sum(min_count=1) if params["how"] == "sum" else grouped.mean()).reset_index()
    out = df
    made: list[tuple[str, str, int]] = []  # (new column, source column, lag)
    for k in lags:
        earlier = reduced.copy()
        earlier[time] = earlier[time] + k  # the value at time t is read by the rows at t + k
        fresh = unique_names([str(c) for c in out.columns] + [f"{c}_lag{k}" for c in columns])[
            len(out.columns) :
        ]
        made.extend(zip(fresh, columns, [k] * len(columns), strict=True))
        earlier = earlier.rename(columns=dict(zip(columns, fresh, strict=True)))
        out = out.merge(earlier, how="left", on=keys)
    out[time] = original_time.array  # the column as it came, not the wide copy
    return ModuleOutput(out, notes=_lag_notes(out, made, time, step))


LAG_EMPTY_SHARE = 0.9  # a lag column empty on more of the rows than this is reported


def _lag_notes(out, made: list[tuple[str, str, int]], time: str, step: float) -> tuple[dict, ...]:
    """What to tell about a new lag column that is empty on nearly every row: almost no row has
    a row exactly ``k`` steps of the time before it in its group."""
    notes = []
    for name, source, k in made:
        if not len(out) or not out[source].notna().any():
            continue
        empty = float(out[name].isna().mean())
        if empty >= LAG_EMPTY_SHARE:
            notes.append(
                {
                    "message": (
                        f"'{name}' is empty on {empty:.0%} of the rows: almost no row has a row "
                        f"exactly {k * step:g} of '{time}' before it in its group. A likely cause "
                        "is a time written as a date for something that comes once a month: a "
                        "date counts in days, so give a month number that rises by one instead. "
                        "Another is a group (by) that is nearly one row each"
                    ),
                    "kind": "lag_empty",
                    "column": name,
                    "empty": round(empty, 4),
                }
            )
    return tuple(notes)


_WINDOW_STATS = ("mean", "std", "min", "max", "sum", "count")


def _window_stats(text: str) -> list[str]:
    """The statistics named in a comma-separated list, without repeats."""
    stats = [part.strip() for part in text.split(",") if part.strip()]
    unknown = [stat for stat in stats if stat not in _WINDOW_STATS]
    if unknown or not stats:
        raise ModuleError(f"stats must name one or more of {', '.join(_WINDOW_STATS)}")
    return list(dict.fromkeys(stats))


def _order_values(values, name):
    """The order column as numbers or dates; text must be a date written year-month-day (a time
    of day may follow)."""
    kind = pd.api.types.infer_dtype(values, skipna=True)
    if kind in ("string", "date", "datetime", "datetime64"):
        values = registry.read_dates(values, f"order column '{name}'", hint="")
    elif pd.api.types.is_bool_dtype(values) or not (
        pd.api.types.is_numeric_dtype(values) or pd.api.types.is_datetime64_any_dtype(values)
    ):
        raise ModuleError(f"order column '{name}' must hold numbers or dates")
    return values


class _Rows(BaseIndexer):
    """Window bounds given row by row, for rows sorted by group and order."""

    def __init__(self, start, end):
        super().__init__()
        self.start, self.end = start, end

    def get_window_bounds(
        self, num_values=0, min_periods=None, center=None, closed=None, step=None
    ):
        return self.start, self.end


def _is_date(key):
    return pd.api.types.is_datetime64_any_dtype(key)


def _time_numbers(key):
    """Numbers as they are, dates as days from 1970, so that two columns compare."""
    if _is_date(key):
        days = (key - pd.Timestamp("1970-01-01")) / pd.Timedelta(days=1)
        return days.to_numpy(dtype="float64", na_value=np.nan)
    return key.to_numpy(dtype="float64", na_value=np.nan)


def _order_numbers(key):
    """The order column as floats: numbers as they are, dates as days from the earliest."""
    if _is_date(key):
        return ((key - key.min()) / pd.Timedelta(days=1)).to_numpy(dtype="float64", na_value=np.nan)
    return key.to_numpy(dtype="float64", na_value=np.nan)


def _span_rows(run, order, span, side):
    """The first row and the row after the last of each window of a range of the order, for rows
    sorted by group and order: the rows whose order is within ``span`` before the row's (the row's
    own order and later ones are left out), within ``span`` after it (the row's own order and
    earlier ones are left out), or within half of ``span`` either side of it (itself and the rows
    of its own order included). A group is a ``run``; the order values are replaced by their
    ranks so that a group and an order make one sorted whole number to search."""
    # for 0.3 - 0.1 not being 0.2: a row on the edge of the range is in. The floats of large
    # orders are coarse (1.7e9 has gaps of 2.4e-7), so allow for their size too.
    finite = order[np.isfinite(order)]
    slack = max(span * 1e-6, 4 * np.spacing(np.abs(finite).max()) if len(finite) else 0.0)
    reach = span / 2 if side == "around" else span
    low = order - reach - slack
    high = order + reach + slack
    bounds = {"before": [low], "after": [high], "around": [low, high]}[side]
    ranked = np.unique(np.concatenate([order, *bounds]))
    width = len(ranked) + 1

    def key(values):
        return run * width + np.searchsorted(ranked, values)

    rows = key(order)
    if side == "after":  # after the rows of its own order
        return np.searchsorted(rows, rows, side="right"), np.searchsorted(rows, key(high), "right")
    start = np.searchsorted(rows, key(low), side="left")
    if side == "around":
        return start, np.searchsorted(rows, key(high), side="right")
    return start, np.searchsorted(rows, rows, side="left")  # before the rows of its own order


def _window_rows(groups, order, same, window, span, side):
    """The first row and the row after the last of each window, for rows sorted by group and
    order: ``window`` rows centred on the row (itself included), the ``window`` rows whose order
    is earlier than the row's, or the ``window`` rows whose order is later; or, for a ``span``,
    the rows within a range of the order. No window goes over the edge of its group. ``same``
    holds the order as it is, to tell rows of one order from the others."""
    n = len(groups)
    rows = np.arange(n)
    group_new = np.ones(n, dtype=bool)
    group_new[1:] = groups[1:] != groups[:-1]
    first = np.flatnonzero(group_new)
    last = np.append(first[1:], n)
    run = np.cumsum(group_new) - 1
    if span:
        return _span_rows(run, order, span, side)
    group_start, group_end = first[run], last[run]
    if side == "around":
        reach = window // 2
        return np.maximum(rows - reach, group_start), np.minimum(rows + reach + 1, group_end)
    # the rows that share the row's order are a tie: a window ends before the tie, or starts after
    tie_new = group_new.copy()
    tie_new[1:] |= same[1:] != same[:-1]
    ties = np.flatnonzero(tie_new)
    tie = np.cumsum(tie_new) - 1
    if side == "after":
        tie_end = np.append(ties[1:], n)[tie]
        return tie_end, np.minimum(tie_end + window, group_end)
    tie_start = ties[tie]
    return np.maximum(tie_start - window, group_start), tie_start


def rolling(df, params, ctx):
    """Add statistics of the values around each row: ``column_before5_mean`` is the mean of the
    5 rows before it, ``column_around5_std`` the standard deviation of the 5 rows centred on it
    (itself included). The rows are taken in the order of the ``order`` column within each ``by``
    group. ``before`` reads only rows whose order is earlier than the row's, and ``after`` only rows
    whose order is later (so rows with the same order do not read each other); ``around`` reads the
    rows next to the row, whatever their order. ``after`` and ``around`` read rows that come later,
    so they suit data whose later rows are known when a row is predicted, not a forecast.
    A row with no ``order`` or no ``by`` value gets empty values and is left out of the windows of
    the others. A window at the edge of a group is shorter. ``columns`` may name the ``order``
    column itself when it holds numbers (one of dates is left out): with a window of 1 before,
    its ``max`` is the order of the row before, such as the time of the previous event."""
    order = require_column(df, params["order"])
    by = pick_columns(df, params["by"]) if params["by"] else []
    if order in by:
        raise ModuleError("by cannot include the order column")
    if len(set(by)) != len(by) or len(set(params["columns"])) != len(params["columns"]):
        raise ModuleError("by and columns cannot name a column twice")
    if not params["columns"]:
        raise ModuleError("name the columns to summarize")
    # an order column of numbers is summarized like any other; one of dates is left out
    dated = not pd.api.types.is_numeric_dtype(df[order])
    columns = [
        c for c in pick_columns(df, params["columns"]) if c not in by and not (dated and c == order)
    ]
    if not columns:
        raise ModuleError(
            "the columns to summarize cannot be only the by columns or an order column of dates"
        )
    for column in columns:
        if not pd.api.types.is_numeric_dtype(df[column]):
            raise ModuleError(f"column '{column}' is not numeric")
    key = _order_values(df[order], order).reset_index(drop=True)
    window, span, side = params["window"], params["span"], params["side"]
    around = side == "around"
    if (window > 0) == (span > 0):
        raise ModuleError("name a window (a number of rows) or a span (a range of the order)")
    if around and window > 0 and window % 2 == 0:
        raise ModuleError("an around window must have an odd number of rows")
    stats = _window_stats(params["stats"])
    check_cells(len(df), len(df.columns) + len(columns) * len(stats))
    base = df[[*by, *columns]].reset_index(drop=True)
    sorting = base[by].set_axis([f"by{i}" for i in range(len(by))], axis=1).assign(order=key.array)
    position = sorting.sort_values(list(sorting.columns), kind="stable").index.to_numpy()
    ordered = base.iloc[position]
    if by:  # a row with no group value is -1: a run of its own, left empty below
        groups = ordered.groupby(by, sort=False).ngroup().to_numpy()
    else:
        groups = np.zeros(len(ordered), dtype=np.int64)
    ordered_key = key.iloc[position]
    numbers = _order_numbers(ordered_key)
    same = ordered_key.to_numpy() if _is_date(ordered_key) else numbers
    start, end = _window_rows(groups, numbers, same, window, span, side)
    label = (
        f"{side}_span{np.format_float_positional(span, trim='-')}" if span else f"{side}{window}"
    )
    usable = ordered_key.notna().to_numpy() & (groups >= 0)  # in the windows and given values
    names = unique_names(
        [str(c) for c in df.columns] + [f"{c}_{label}_{stat}" for c in columns for stat in stats]
    )[len(df.columns) :]
    out = df.copy()
    fresh = iter(names)
    for column in columns:
        values = ordered[column].reset_index(drop=True).where(usable)
        summary = values.rolling(_Rows(start, end), min_periods=1).agg(stats)
        summary[~usable] = np.nan
        summary.index = position
        summary = summary.reindex(range(len(df)))
        for stat in stats:
            out[next(fresh)] = summary[stat].to_numpy()
    return out


def rank(df, params, ctx):
    """Add the rank of ``column`` within each ``by`` group (all rows when ``by`` is empty): with
    ``how`` percent, the number of values at most as large as the smallest value tied with the row,
    divided by the number of values in the group (pandas ``rank(method="min", pct=True)``), so the
    smallest is 1/n and the largest 1; with dense, 1 for the smallest value, 2 for the next one
    above it and so on, tied values sharing a rank. With ``among``, the rows of each ``among`` group
    inside a ``by`` group are first reduced to their mean, and the rank is that of the group's mean
    among the groups of its ``by`` group; every row of an ``among`` group gets that rank. A row with
    no value (or no ``by`` or ``among`` value) gets an empty rank and is left out of the others'."""
    column = require_column(df, params["column"])
    if not pd.api.types.is_numeric_dtype(df[column]):
        raise ModuleError(f"column '{column}' is not numeric")
    by = pick_columns(df, params["by"]) if params["by"] else []
    among = require_column(df, params["among"]) if params["among"] else ""
    if len(set(by)) != len(by):
        raise ModuleError("by cannot name a column twice")
    if column in by or column == among or among in by:
        raise ModuleError("column, by and among must be different columns")
    dense = params["how"] == "dense"
    check_cells(len(df), len(df.columns) + 1)
    options = {"method": "dense" if dense else "min", "pct": not dense}
    if among:
        means = df.groupby([*by, among], observed=True)[column].mean()
        if by:
            means = means.groupby(level=list(range(len(by))), observed=True).rank(**options)
        else:
            means = means.rank(**options)
        found = means.rename("rank").reset_index()
        values = df[[*by, among]].merge(found, on=[*by, among], how="left")["rank"].to_numpy()
    elif by:
        values = df.groupby(by, observed=True)[column].rank(**options).to_numpy()
    else:
        values = df[column].rank(**options).to_numpy()
    name = unique_names(
        [str(c) for c in df.columns] + [f"{column}_{'dense_' if dense else ''}rank"]
    )
    return _with_column(df, name[-1], values)


def _with_column(df: pd.DataFrame, name: str, values) -> pd.DataFrame:
    """``df`` with the column ``name`` set to ``values``, as a new frame that does not copy the
    other columns; unlike ``df.assign(**{name: values})``, any name works ("self" too)."""
    out = df.copy(deep=False)
    out[name] = values
    return out


def calc(df, params, ctx):
    """Add the column ``name``, computed by ``expression`` from the other columns (see
    ``fione.modules.expression``); the rows and the other columns stay as they are."""
    name = params["name"].strip()
    if not name:
        raise ModuleError("name the new column")
    if name in df.columns:
        raise ModuleError(f"column '{name}' already exists")
    check_cells(len(df), len(df.columns) + 1)
    values, infinite = evaluate(params["expression"], df)
    out = _with_column(df, name, values)
    return ModuleOutput(out, notes=_calc_notes(infinite, len(df)))


def _calc_notes(infinite: int, rows: int) -> tuple[dict, ...]:
    """What to tell about the rows whose result was infinite, which is left empty."""
    if not infinite:
        return ()
    message = (
        f"{infinite} of {rows} rows have an infinite result (a division by zero, the logarithm "
        "of 0 or too large a number); it is left empty."
    )
    return ({"message": message, "kind": "calc_infinite", "rows_infinite": infinite, "rows": rows},)


def cslice(df, params, ctx):
    return df[pick_columns(df, params["columns"])]


def floor(df, params, ctx):
    columns, matrix = numeric_matrix(df, params["columns"])
    return pd.DataFrame(np.floor(matrix), columns=columns)


def fillna(df, params, ctx):
    fill = df.ffill if params["method"] == "forward" else df.bfill
    return fill(axis=params["axis"], limit=params["maxlen"])


def cor(df, params, ctx):
    check_cells(len(pick_columns(df, params["columns"])), len(pick_columns(df, params["columns"])))
    columns, matrix = numeric_matrix(df, params["columns"])
    data = pd.DataFrame(matrix, columns=columns)
    # "use" wins, otherwise na_rm picks 'complete.obs' and its absence 'everything'.
    use = params["use"] or ("complete.obs" if params["na_rm"] else "everything")
    missing = data.isna().any()
    if use == "all.obs" and missing.any():
        raise ModuleError("use 'all.obs' needs data without missing values")
    if use == "complete.obs":
        data = data.dropna()
    result = data.corr(method=params["method"])
    if use == "everything":  # a gap in a column makes every correlation with it unknown
        result.loc[missing.to_numpy(), :] = np.nan
        result.loc[:, missing.to_numpy()] = np.nan
    return pd.DataFrame(result.to_numpy(), columns=columns)


_PIVOT_AGGS = ("first", "sum", "mean", "min", "max", "count")


def _labels(values: pd.Index) -> list[str]:
    """The values as column names, a whole number the same whether it is stored as float or
    integer (``calc`` gives decimal numbers, so a team id of 1104 would otherwise become the
    name ``1104.0``, which no key written 1104 matches)."""
    if pd.api.types.is_float_dtype(values.dtype):
        v = values.to_numpy(dtype=float)
        if len(v) and np.isfinite(v).all() and (v == np.round(v)).all() and np.abs(v).max() < 1e15:
            return [str(int(x)) for x in v]
    return [str(c) for c in values]


def pivot(df, params, ctx):
    names = [require_column(df, params[k]) for k in ("index", "column", "value")]
    if len(set(names)) != 3:
        raise ModuleError("index, column and value must be three different columns")
    index, column, value = names
    agg = params["agg"]
    if agg not in ("first", "count") and (
        not pd.api.types.is_numeric_dtype(df[value]) or pd.api.types.is_bool_dtype(df[value])
    ):
        raise ModuleError(f"agg '{agg}' needs a numeric value column, and '{value}' is not one")
    check_cells(df[index].nunique(), df[column].nunique() + 1)
    groups = df.groupby([index, column])  # rows with an empty index or column are left out
    if agg == "sum":
        cells = groups[value].sum(min_count=1)  # a cell with nothing to add up stays empty
    else:
        cells = getattr(groups[value], agg)()
    table = cells.unstack()
    table.columns = _labels(table.columns)
    notes = _pivot_notes(df, index, column, groups[value].count() if agg == "first" else None)
    return ModuleOutput(table.reset_index(), notes=notes)


def _pivot_notes(df, index: str, column: str, cell_values) -> tuple[dict, ...]:
    """What to tell about rows that did not get a cell of their own: the rows with an empty index
    or column value (left out), and, when ``cell_values`` (the number of values in each cell) is
    given, the cells that hold more than one value although only the first is kept."""
    notes = []
    left_out = df[df[index].isna() | df[column].isna()]
    if len(left_out):
        gone = left_out[index].dropna().drop_duplicates()
        gone = int((~gone.isin(df.loc[df[column].notna(), index])).sum())
        text = (
            f"{len(left_out)} of {len(df)} rows have no '{index}' or no '{column}' and are left "
            "out of the table"
        )
        if gone:
            text += f"; {gone} values of '{index}' have no row in it because of that"
        notes.append(
            {
                "message": text + ".",
                "kind": "pivot_rows_left_out",
                "rows_left_out": len(left_out),
                "rows": len(df),
                "index_values_lost": gone,
            }
        )
    if cell_values is not None:
        shared = cell_values[cell_values > 1]
        if len(shared):
            notes.append(
                {
                    "message": (
                        f"{len(shared)} of {len(cell_values)} cells hold more than one value "
                        f"({int(shared.sum())} values); only the first of each is kept. "
                        "Set agg to sum, mean, min, max or count to combine them."
                    ),
                    "kind": "pivot_cells_shared",
                    "cells_shared": len(shared),
                    "cells": len(cell_values),
                }
            )
    return tuple(notes)


def unpivot(df, params, ctx):
    keep = pick_columns(df, params["keep"]) if params["keep"] else []
    melted = pick_columns(df, params["columns"]) if params["columns"] else None
    if melted is None:  # every column that is not kept
        melted = [str(c) for c in df.columns if c not in keep]
    elif set(melted) & set(keep):
        raise ModuleError("a column cannot be both kept and unpivoted")
    if not melted:
        raise ModuleError("no column is left to unpivot")
    name, value = params["name"], params["value"]
    if len({name, value, *keep}) != len(keep) + 2:
        raise ModuleError("name, value and the kept columns must all be different")
    check_cells(len(df) * len(melted), len(keep) + 2)
    return df.melt(id_vars=keep, value_vars=melted, var_name=name, value_name=value)


def _typed(series: pd.Series, column: str, text: str):
    """``text`` converted to what a comparison with (or assignment to) the column needs."""
    dtype = series.dtype
    try:
        if pd.api.types.is_bool_dtype(dtype):
            if text.lower() not in ("true", "false"):
                raise ValueError(text)
            return text.lower() == "true"
        if pd.api.types.is_integer_dtype(dtype):
            return int(text)
        if pd.api.types.is_float_dtype(dtype):
            return float(text)
    except ValueError:
        raise ModuleError(f"'{text}' does not fit column '{column}'") from None
    if pd.api.types.is_datetime64_any_dtype(dtype) or _holds_dates(series):
        return _date_literal(text, column, getattr(dtype, "tz", None))
    if pd.api.types.is_string_dtype(dtype) or pd.api.types.is_object_dtype(dtype):
        return text
    raise ModuleError(f"column '{column}' of type {dtype} is not supported here")


def _holds_dates(series: pd.Series) -> bool:
    """A column of dates without a time (a CSV's year-month-day column, stored as date32), which
    a module reads as ``datetime.date`` objects rather than as datetime64."""
    return pd.api.types.is_object_dtype(series.dtype) and (
        pd.api.types.infer_dtype(series, skipna=True) == "date"
    )


def _date_literal(text: str, column: str, zone) -> pd.Timestamp:
    """``text`` as a date written year-month-day (a time of day may follow, else midnight), in
    the time zone of the column if it has one."""
    bad = ModuleError(f"'{text}' does not fit column '{column}'; write a date as 2015-07-01")
    if registry.DATE_TEXT.fullmatch(text) is None:
        raise bad
    try:
        stamp = pd.Timestamp(text.strip())
    except (ValueError, OverflowError):
        raise bad from None
    if pd.isna(stamp):
        raise bad
    if zone is None:
        if stamp.tzinfo is not None:
            raise bad
        return stamp
    try:
        return stamp.tz_localize(zone) if stamp.tzinfo is None else stamp.tz_convert(zone)
    except ValueError:  # a time that the clock skips or shows twice when it is put back
        raise ModuleError(
            f"'{text}' does not exist or is ambiguous in the time zone of column '{column}'"
        ) from None


def _comparison(df: pd.DataFrame, text: str, held: list[str], notes: list[dict]) -> np.ndarray:
    found = _CONDITION.fullmatch(text.strip())
    if found is None:
        if empty := _EMPTINESS.fullmatch(text.strip()):
            column = require_column(df, empty["column"].strip())
            return (df[column].notna() if empty["no"] else df[column].isna()).to_numpy()
        raise ModuleError(
            f"cannot read the condition '{_HELD.sub(lambda m: held[int(m[1])], text.strip())}';"
            " use: column == value, column is empty or column is not empty"
        )
    column = require_column(df, found["column"].strip())
    series = df[column]
    written = found["value"].strip()
    if quoted := _HELD.fullmatch(written):
        written = held[int(quoted[1])]
    elif _HELD.search(written):
        raise ModuleError(f"write nothing after the closing quote in '{text.strip()}'")
    value = _typed(series, column, written)
    if _holds_dates(series):
        series = pd.to_datetime(series)  # each date at midnight, to compare with the timestamp
    elif found["op"] in ("==", "!=") and isinstance(value, str) and not (series == value).any():
        notes.append(_absent_note(column, found["op"], value))
    return np.asarray(_COMPARE[found["op"]](series, value).fillna(False), dtype=bool)


def _absent_note(column: str, op: str, value: str) -> dict:
    """The note for a text value that no row of the column holds: == then matches no row and !=
    every row, which is most often a value written otherwise (in quotes, a typo, another case)."""
    outcome = "matches no row" if op == "==" else "holds for every row"
    return {
        "message": f"no row of column '{column}' holds the value '{value}', so the condition"
        f" '{column} {op} {value}' {outcome}; check how the value is written in the column",
        "kind": "condition_value_absent",
        "column": column,
        "value": value,
    }


def _set_aside_quoted(conditions: str) -> tuple[str, list[str]]:
    """``conditions`` with each value quoted right after an operator replaced by a marker, and
    those values (without their quotes), so that & and | inside them do not split the terms."""
    if "\x00" in conditions:  # the marker below: never in what is written
        raise ModuleError("the conditions hold a NUL character")
    held: list[str] = []
    parts, start = [], 0
    while found := _QUOTED.search(conditions, start):
        quote = found[1]
        end = conditions.find(quote, found.end())
        if end < 0:
            raise ModuleError(
                f"a quoted value is not closed in '{conditions.strip()}'; a value that itself"
                f' begins with a quote goes in the other quotes, such as "\'76ers"'
            )
        parts.append(conditions[start : found.start(1)] + f"\x00{len(held)}\x00")
        held.append(conditions[found.end() : end])
        start = end + 1
    parts.append(conditions[start:])
    return "".join(parts), held


def row_mask(df: pd.DataFrame, conditions: str, notes: list[dict] | None = None) -> np.ndarray:
    """Rows matching ``col op value`` terms (ops ``== != < <= > >=``, each with a space on both
    sides) or ``col is empty`` / ``col is not empty`` terms, joined by ``&`` and ``|``; ``&``
    binds tighter. A value in double or single quotes is taken as written (spaces, ``&`` and
    ``|`` included). Empty conditions match every row. A text value compared by == or != that no
    row holds adds a note to ``notes``."""
    if not conditions.strip():
        return np.ones(len(df), dtype=bool)
    text, held = _set_aside_quoted(conditions)
    found: list[dict] = []
    mask = np.zeros(len(df), dtype=bool)
    for either in text.split("|"):
        both = np.ones(len(df), dtype=bool)
        for term in either.split("&"):
            both &= _comparison(df, term, held, found)
        mask |= both
    if notes is not None:
        notes.extend({n["message"]: n for n in found}.values())  # each once
    return mask


def replace(df, params, ctx):
    column = require_column(df, params["column"])
    value = _typed(df[column], column, params["value"])
    if _holds_dates(df[column]):
        if value != value.normalize():
            raise ModuleError(
                f"column '{column}' holds dates without a time of day; write a date as 2015-07-01"
            )
        value = value.date()
    df = df.copy()
    notes: list[dict] = []
    try:
        df.loc[row_mask(df, params["row_conditions"], notes), column] = value
    except OutOfBoundsDatetime:
        raise ModuleError(
            f"'{params['value']}' is out of the range of the dates of '{column}'"
        ) from None
    return ModuleOutput(df, notes=tuple(notes))


def rename(df, params, ctx):
    """Give the columns ``columns`` the names ``names``, in the same order; the other columns and
    the values stay. Two columns can swap their names."""
    old, new = params["columns"], [n.strip() for n in params["names"]]
    if not old or len(old) != len(new):
        raise ModuleError("name the columns to rename and as many new names, in the same order")
    pick_columns(df, old)
    if len(set(old)) != len(old):
        raise ModuleError("each column can be renamed once")
    if not all(new):
        raise ModuleError("a new name cannot be empty")
    if len(set(new)) != len(new):
        raise ModuleError("the new names must differ from each other")
    taken = [n for n in new if n in df.columns and n not in old]
    if taken:
        raise ModuleError(f"other columns already have the names {taken}")
    return df.rename(columns=dict(zip(old, new, strict=True)))


def rslice(df, params, ctx):
    notes: list[dict] = []
    kept = df[row_mask(df, params["row_conditions"], notes)]
    return ModuleOutput(kept, notes=tuple(notes))


def sort(df, params, ctx):
    column = require_column(df, params["column"])
    return df.sort_values(column, ascending=params["ascending"], kind="stable", na_position="last")


def split(df, params, ctx):
    ratios = {
        "train": params["train_ratio"],
        "valid": params["valid_ratio"],
        "test": params["test_ratio"],
    }
    if ratios["train"] <= 0:
        raise ModuleError("train_ratio must be greater than 0")
    total = sum(ratios.values())
    ends = np.cumsum([ratios["train"], ratios["valid"], ratios["test"]]) / total
    cuts = [0] + [int(len(df) * fraction + 1e-9) for fraction in ends[:2]] + [len(df)]
    first = ("train", "valid", "test").index(params["part"])
    order = np.random.default_rng(params["seed"]).permutation(len(df))
    return df.iloc[np.sort(order[cuts[first] : cuts[first + 1]])]


def tokenize(df, params, ctx):
    """One token per row with a gap after each document. ``word`` takes runs of letters, digits
    and ``_`` (a run of Japanese letters is one token); ``japanese`` splits Japanese into words."""
    column = params["target_column"]
    texts = text_column(df, column)
    words = word_splitter(with_mode(params, texts), STOP_WORDS)
    # every token is at least one character, so this bounds the rows of the result
    check_cells(int(texts.str.len().fillna(0).sum()) + len(df), 1)
    tokens: list[str | None] = []
    for text in texts:
        if isinstance(text, str):
            tokens.extend(words(text))
            check_cells(len(tokens), 1)  # in japanese mode one sign can become several words
        tokens.append(None)  # a gap ends each document
    return pd.DataFrame({column: pd.Series(tokens, dtype="str")})


_op("cbind", "Combine columns", {"other_dataset_id": _OTHER}, ("other_dataset_id",), cbind)
_op(
    "concat",
    "Concatenate datasets",
    {"other_dataset_id": _OTHER, "axis": {"type": "integer", "enum": [0, 1], "default": 1}},
    ("other_dataset_id",),
    concat,
)
_op(
    "calc",
    "Add a calculated column",
    {
        "name": _NAME,
        "expression": {
            "type": "string",
            "maxLength": 1000,
            "description": (
                'numbers and columns (col("a b") for names with spaces or symbols); + - * / **'
                ' == != < <= > >= & | ~ (1 or 0; team == "home" for text); abs sqrt log log1p exp'
                " floor sin cos radians min2 max2 mod2 atan2 clip isnull where(cond, x, y); rowsum"
                ' rowmean rowcount rowmax rowmin of values or patterns ("x_*"); days(date column);'
                " number(text column); rownumber(); listmean listmin listmax liststd"
                " listquantile(column, q) of JSON lists; nan. Infinite is empty."
            ),
        },
    },
    ("name", "expression"),
    calc,
)
_op(
    "cor",
    "Compute correlation",
    {
        "columns": _COLUMNS,
        "method": {"type": "string", "enum": ["pearson", "spearman"], "default": "pearson"},
        "use": {
            "type": "string",
            "enum": ["", "everything", "all.obs", "complete.obs"],
            "default": "",
        },
        "na_rm": {"type": "boolean", "default": False},
    },
    (),
    cor,
)
_op("cslice", "Slice columns", {"columns": _COLUMNS}, (), cslice)
_op(
    "fillna",
    "Fill missing values",
    {
        "method": {"type": "string", "enum": ["forward", "backward"], "default": "forward"},
        "axis": {"type": "integer", "enum": [0, 1], "default": 0},
        "maxlen": {"type": "integer", "minimum": 1, "default": 1},
    },
    (),
    fillna,
)
_op("floor", "Apply floor", {"columns": _COLUMNS}, (), floor)
_op(
    "join",
    "Join datasets by key columns",
    {
        "other_dataset_id": _OTHER,
        "key": {**_COLUMN, "default": ""},
        "keys": _COLUMNS,
        "other_key": {**_COLUMN, "default": "", "column_of": "other_dataset"},
        "other_keys": _OTHER_COLUMNS,
        "summarize": {"type": "boolean", "default": False},
        "stats": {"type": "string", "maxLength": 100, "default": _SUMMARY_DEFAULT},
        "columns": _OTHER_COLUMNS,
        "time": {**_COLUMN, "default": ""},
        "other_time": {**_COLUMN, "default": "", "column_of": "other_dataset"},
        "span": {"type": "number", "minimum": 0, "maximum": 1e12, "default": 0},
    },
    ("other_dataset_id",),
    join,
)
_op(
    "group",
    "Summarize rows by key",
    {
        "key": {**_COLUMN, "default": ""},
        "keys": _COLUMNS,
        "keep": _COLUMNS,
        "stats": {"type": "string", "maxLength": 100, "default": "mean,min,max,sum"},
        "columns": _COLUMNS,
    },
    (),
    group,
)
_op(
    "lag",
    "Add values from earlier times",
    {
        "time": _COLUMN,
        "by": _COLUMNS,
        "columns": _COLUMNS,
        "lags": {"type": "string", "maxLength": 200, "default": "1"},
        "step": {"type": "number", "minimum": 0, "default": 1},
        "how": {"type": "string", "enum": ["mean", "sum"], "default": "mean"},
    },
    ("time", "columns"),
    lag,
)
_op(
    "pivot",
    "Pivot table",
    {
        "index": _COLUMN,
        "column": _COLUMN,
        "value": _COLUMN,
        "agg": {"type": "string", "enum": list(_PIVOT_AGGS), "default": "first"},
    },
    ("index", "column", "value"),
    pivot,
)
_op(
    "unpivot",
    "Unpivot columns into rows",
    {
        "keep": _COLUMNS,
        "columns": _COLUMNS,
        "name": {**_NAME, "default": "variable"},
        "value": {**_NAME, "default": "value"},
    },
    (),
    unpivot,
)
_op("rbind", "Combine rows", {"other_dataset_id": _OTHER}, ("other_dataset_id",), rbind)
_op(
    "rename", "Rename columns", {"columns": _COLUMNS, "names": _NAMES}, ("columns", "names"), rename
)
_op(
    "rank",
    "Add the rank within a group",
    {
        "column": _COLUMN,
        "by": _COLUMNS,
        "among": {**_COLUMN, "default": ""},
        "how": {"type": "string", "enum": ["percent", "dense"], "default": "percent"},
    },
    ("column",),
    rank,
)
_op(
    "replace",
    "Replace values",
    {
        "column": _COLUMN,
        "row_conditions": _CONDITIONS,
        "value": {"type": "string", "maxLength": 1000},
    },
    ("column", "value"),
    replace,
)
_op(
    "rolling",
    "Add statistics of nearby values",
    {
        "order": _COLUMN,
        "by": _COLUMNS,
        "columns": _COLUMNS,
        "window": {"type": "integer", "minimum": 0, "maximum": 1_000_000, "default": 0},
        "span": {"type": "number", "minimum": 0, "default": 0},
        "side": {"type": "string", "enum": ["before", "around", "after"], "default": "before"},
        "stats": {"type": "string", "maxLength": 100, "default": "mean"},
    },
    ("order", "columns"),
    rolling,
)
_op("rslice", "Slice rows", {"row_conditions": _CONDITIONS}, (), rslice)
_op(
    "sort",
    "Sort",
    {"column": _COLUMN, "ascending": {"type": "boolean", "default": True}},
    ("column",),
    sort,
)
_op(
    "split",
    "Split into train, valid and test",
    {
        "part": {"type": "string", "enum": ["train", "valid", "test"], "default": "train"},
        "train_ratio": {"type": "number", "minimum": 0, "default": 70},
        "valid_ratio": {"type": "number", "minimum": 0, "default": 15},
        "test_ratio": {"type": "number", "minimum": 0, "default": 15},
        "seed": {"type": "integer", "minimum": 0, "maximum": 2**31 - 1, "default": 0},
    },
    (),
    split,
)
_op(
    "tokenize",
    "Tokenize text",
    {"target_column": _COLUMN, **token_params(False, False, False)},
    ("target_column",),
    tokenize,
)
