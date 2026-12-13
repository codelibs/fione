"""What counts as a number written as text, shared by reading an upload and predicting."""

import pandas as pd
import pyarrow as pa
import pyarrow.csv as pacsv

# 1,234 and 1,234,567.8 (no leading zero), or plain digits without leading zeros
THOUSANDS_NUMBER = r"^-?([1-9][0-9]{0,2}(,[0-9]{3})+|0|[1-9][0-9]*)(\.[0-9]+)?$"
# a number the reader reads (a sign, a point at either end, an exponent), without a leading zero
PLAIN_NUMBER = r"^[+-]?((0|[1-9][0-9]*)(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$"
FLOAT_MARK = r"[.eE]"
# what the CSV reader reads as missing, and ?, which it reads as text; in a column of numbers a
# cell like this, after trimming blanks, is missing
NULL_TEXTS = pa.array([*pacsv.ConvertOptions().null_values, "?"])
MAX_EXACT_FLOAT_INT = 2**53  # integers up to this magnitude survive a float64 round trip


def marked_numbers(levels: pd.Series) -> pd.Series:
    """The values of ``levels`` (the values a model learned for a text column) that have blanks
    around them or are ``?``, the numbers first, when all of them are numbers or missing markers
    once trimmed, one is a number, and none is beyond what an upload reads as a number (see
    ``_number_columns``): the column an upload now reads as numbers. Empty when the levels are
    anything else."""
    text = levels[levels.map(lambda value: isinstance(value, str))]
    trimmed = text.str.strip()
    marked = text[(text != trimmed) | (trimmed == "?")]
    markers = trimmed.isin(NULL_TEXTS.to_pylist())
    numbers = trimmed[~markers]
    none = marked.iloc[:0]
    if not len(marked) or not len(numbers) or len(text) != len(levels):
        return none
    if not (numbers.str.fullmatch(PLAIN_NUMBER) | numbers.str.fullmatch(THOUSANDS_NUMBER)).all():
        return none
    fraction = numbers.str.contains(FLOAT_MARK).any()
    whole = numbers[~numbers.str.contains(FLOAT_MARK)].str.replace(",", "").str.lstrip("+")
    limit = MAX_EXACT_FLOAT_INT if fraction else 2**63 - 1
    if any(abs(int(value)) > limit for value in whole):
        return none
    is_marker = markers[marked.index]
    return pd.concat([marked[~is_marker], marked[is_marker]])  # a number first, to show
