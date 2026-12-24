import codecs
import csv
import datetime
import gzip
import hashlib
import io
import itertools
import json
import logging
import re
import sqlite3
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO

import numpy as np
import openpyxl
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
from openpyxl.cell.cell import ERROR_CODES

from fione.data.numbers import FLOAT_MARK as _FLOAT_MARK
from fione.data.numbers import MAX_EXACT_FLOAT_INT as _MAX_EXACT_FLOAT_INT
from fione.data.numbers import NULL_TEXTS as _NULL_TEXTS
from fione.data.numbers import PLAIN_NUMBER as _PLAIN_NUMBER
from fione.data.numbers import THOUSANDS_NUMBER, marked_numbers  # noqa: F401
from fione.projects import documents, images, service, workbook
from fione.projects.service import Dataset, DatasetType
from fione.schema import clean_text
from fione.storage import Storage

log = logging.getLogger(__name__)

# The longest cell the csv module reads, where it detects the delimiter and pads short rows: its
# own limit (131,072 characters) would stop those at one long text; this one still bounds what
# a quote left open to the end of a file holds in memory before the file is refused.
csv.field_size_limit(1 << 26)

_SAMPLE_SIZE = 1 << 20
_COPY_CHUNK = 1 << 20
_BLOCK_SIZE = 1 << 20
_ROW_GROUP_ROWS = 128 * 1024
# A row group holds at most this many cells: the rows of a table of thousands of columns would
# otherwise fill gigabytes (128k rows of 10,000 columns) before the first group is written.
_ROW_GROUP_CELLS = 16 * 1024 * 1024
_MIN_GROUP_ROWS = 1024
_EXPORT_BATCH_ROWS = 50_000
_PAGE_BATCH_ROWS = 8192  # read_dataset_rows
_DELIMITERS = ",;\t|"
_SNIFF_ROWS = 20
# A JSON array is read whole: json.load held about 5.6 times the file (1 GB for a 179 MB array),
# so a larger one is refused with a pointer to JSON Lines, which is read a line at a time.
JSON_ARRAY_MAX_BYTES = 200 * 2**20
_JSON_NOT_UTF8 = "the JSON is not valid UTF-8 (JSON text is always UTF-8); save it as UTF-8"
_JSON_ROWS = 50_000  # rows of a JSON upload written at a time
# The keys of a JSON upload, far past any table Fione can train on: each takes memory of its
# own, whether or not other rows hold it.
JSON_MAX_COLUMNS = 100_000
_GZIP_MAGIC = b"\x1f\x8b"
_TAR_MAGIC, _TAR_MAGIC_AT = b"ustar", 257  # in the header that starts a tar archive
_PARQUET_MAGIC = b"PAR1"  # at both ends of a Parquet file
_ZIP_MAGIC = b"PK\x03\x04"
_EMPTY_ZIP_MAGIC = b"PK\x05\x06"  # a ZIP without an entry
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # .xls, and an .xlsx with a password
_PARQUET_BATCH_ROWS = 8192  # read from a Parquet file at once
# Fewer for texts stored as the difference from the one before: a few bytes can repeat a long
# text for every row, and the size of what is read is only known once it is read.
_DELTA_BATCH_ROWS = 64
_JOINED_BYTES = 64 * 2**20  # of fewer rows read at once, joined before they are converted
_VALUE_BYTES = 200  # of memory a value inside a list or struct takes while its row becomes text
_SHEET_MAX_ROWS = 1_048_576  # what Excel holds; a file can claim any row number
_TITLE_ROWS = 3  # at most, above the header of a sheet with a title
_INDEX_COLUMN = re.compile(r"__index_level_\d+__")  # an unnamed index that pandas wrote
# The bytes one value of a Parquet physical type takes once read, at least.
_PHYSICAL_BYTES = {"BOOLEAN": 1, "INT32": 4, "INT64": 8, "INT96": 8, "FLOAT": 4, "DOUBLE": 8}
_DATE_DAYS = (-719_162, 2_932_896)  # 0001-01-01 to 9999-12-31, in days from 1970-01-01
_UNITS_A_SECOND = {"s": 1, "ms": 10**3, "us": 10**6, "ns": 10**9}


class IngestError(Exception):
    """The upload is not a file Fione can read; the message is meant for the user."""


class _TooLarge(Exception):
    """A Parquet file or a workbook over the size limit once read, told apart from the errors of
    reading a damaged one."""


_PARSE_ERROR = re.compile(r"Expected (\d+) columns?, got (\d+)")


def ingest_error_message(error: IngestError) -> str:
    """The one-line refusal for a CSV Fione cannot read. The parser's own text quotes the
    offending row, which is data, so only the two field counts are kept."""
    message = str(error)
    if not message.startswith("could not parse the CSV"):
        return clean_text(message, 200)
    found = _PARSE_ERROR.search(message)
    detail = f": a row has {found[2]} fields, the header {found[1]}" if found else ""
    return f"could not parse the CSV{detail}"


def _spool(stream: BinaryIO, path: Path, max_bytes: int) -> int:
    """Copy the upload to disk in chunks so it can be re-read; refuse more than ``max_bytes``."""
    total = 0
    with path.open("wb") as out:
        while chunk := stream.read(_COPY_CHUNK):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("too large")
            out.write(chunk)
    return total


def _gunzip(raw: Path, max_bytes: int) -> None:
    """Replace a gzip upload by the file it holds, which ``max_bytes`` bounds as it bounds a
    plain upload."""
    with raw.open("rb") as f:
        if f.read(len(_GZIP_MAGIC)) != _GZIP_MAGIC:
            return
    plain = raw.with_name("unpacked")
    try:
        with gzip.open(raw) as packed:
            _spool(packed, plain, max_bytes)
    except (gzip.BadGzipFile, EOFError, zlib.error) as e:
        raise IngestError("the gzip file is damaged or cut short") from e
    except ValueError as e:  # _spool's size refusal: the file as sent was within the limit
        raise ValueError("too large once unpacked") from e
    plain.replace(raw)
    # an archive's headers decode as text: it would be read as one table of garbled rows
    with raw.open("rb") as f:
        f.seek(_TAR_MAGIC_AT)
        if f.read(len(_TAR_MAGIC)) == _TAR_MAGIC:
            raise IngestError("the gzip file holds a tar archive, not one CSV or JSON file")


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _decode(sample: bytes, encoding: str, final: bool) -> str | None:
    # Incremental, so a multibyte character cut at the end of a partial sample is not an error.
    try:
        return codecs.getincrementaldecoder(encoding)().decode(sample, final)
    except UnicodeDecodeError:
        return None


def _detect_encoding(sample: bytes, final: bool) -> tuple[str, str]:
    """Return ``(encoding, decoded sample)``: UTF-8, else Shift_JIS family, else EUC-JP, else
    Windows-1252 (a file saved by Excel in a Western language)."""
    text = _decode(sample, "utf-8-sig", final)
    if text is not None:
        return ("utf-8-sig" if sample.startswith(codecs.BOM_UTF8) else "utf-8"), text
    candidates = [
        (encoding, text)
        for encoding in ("cp932", "euc_jp")
        if (text := _decode(sample, encoding, final)) is not None
    ]
    if not candidates:
        # Last, as it reads nearly any bytes: only a file that none of the others reads is
        # taken for it, and only as text (no control character but tabs and line ends, which
        # a binary file such as an archive's metadata has).
        text = _decode(sample, "cp1252", final)
        if text is not None and not _CONTROL.search(text):
            return "cp1252", text
        raise IngestError(
            "could not detect the text encoding (expected UTF-8, Shift_JIS, EUC-JP or Windows-1252)"
        )
    # EUC-JP kana often decode as valid cp932, but as half-width katakana noise; prefer the
    # reading with fewer of those (ties go to cp932).
    return min(candidates, key=lambda c: sum("｡" <= ch <= "ﾟ" for ch in c[1]))


def _detect_delimiter(text: str) -> str:
    """Pick the delimiter that splits the leading rows into the most, consistent, fields."""
    best, best_score = ",", (False, 1)
    for delimiter in _DELIMITERS:
        try:
            rows = list(
                itertools.islice(csv.reader(io.StringIO(text), delimiter=delimiter), _SNIFF_ROWS)
            )
        except csv.Error:
            continue
        widths = {len(row) for row in rows if row}
        if max(widths, default=0) < 2:
            continue
        score = (len(widths) == 1, max(widths))
        if score > best_score:
            best, best_score = delimiter, score
    return best


def _quoted_line_break(text: str, delimiter: str) -> bool:
    """Whether a quoted cell of the sample holds a line break (a text of several lines)."""
    try:
        return any(
            "\n" in cell or "\r" in cell
            for row in csv.reader(io.StringIO(text), delimiter=delimiter)
            for cell in row
        )
    except csv.Error:  # a sample the csv module cannot read: read it as one that may
        return True


def _inspect(path: Path) -> tuple[str, str, bool]:
    """Return ``(encoding, delimiter, whether a quoted cell holds a line break)`` from a leading
    sample of the file."""
    with path.open("rb") as f:
        sample = f.read(_SAMPLE_SIZE)
        final = len(sample) < _SAMPLE_SIZE
    encoding, text = _detect_encoding(sample, final)
    if not text.strip():
        raise IngestError("empty file")
    if not final and "\n" in text:
        text = text[: text.rindex("\n") + 1]  # drop the line cut by the sample boundary
    delimiter = _detect_delimiter(text)
    return encoding, delimiter, _quoted_line_break(text, delimiter)


def one_line(name: str) -> str:
    """``name`` trimmed and on one line, a line break becoming a space."""
    return " ".join(part.strip() for part in name.splitlines() if part.strip())


def unique_names(raw: list[str]) -> list[str]:
    """``raw`` as column names: trimmed, never empty or repeated, and on one line. A browser
    sends a form's line breaks back as other characters, so such a name could not be chosen."""
    names: list[str] = []
    used: set[str] = set()
    suffixes: dict[str, int] = {}  # where to go on for a name that repeats
    for position, name in enumerate(raw, start=1):
        name = one_line(name) or f"column_{position}"
        candidate = name
        if candidate in used:
            suffix = suffixes.get(name, 2)
            while (candidate := f"{name}_{suffix}") in used:
                suffix += 1
            suffixes[name] = suffix + 1
        used.add(candidate)
        names.append(candidate)
    return names


def _open_csv(
    path: Path,
    encoding: str,
    delimiter: str,
    block_size: int,
    column_types: dict[str, pa.DataType],
    multiline: bool,
) -> pacsv.CSVStreamingReader:
    # A quoted line break is read inside its cell only with newlines_in_values, which costs a
    # slower pass (10 to 40% on large files), so it is asked for only when a file has one.
    return pacsv.open_csv(
        path,
        read_options=pacsv.ReadOptions(encoding=encoding, block_size=block_size),
        parse_options=pacsv.ParseOptions(delimiter=delimiter, newlines_in_values=multiline),
        convert_options=pacsv.ConvertOptions(
            strings_can_be_null=True,
            column_types=column_types,
        ),
    )


def _write_parquet(
    reader: pacsv.CSVStreamingReader, names: list[str], out: Path
) -> tuple[int, pa.Schema]:
    for name, field in zip(names, reader.schema, strict=True):
        if pa.types.is_binary(field.type):  # pyarrow infers binary for invalid UTF-8
            raise IngestError(f"column {name!r} contains text that is not valid UTF-8")
    schema = pa.schema(
        [(name, field.type) for name, field in zip(names, reader.schema, strict=True)]
    )
    rows = 0
    pending: list[pa.RecordBatch] = []
    pending_rows = 0
    group_rows = _group_rows(len(names))
    with pq.ParquetWriter(out, schema) as writer:
        for batch in reader:
            rows += batch.num_rows
            pending.append(batch.rename_columns(names))
            pending_rows += batch.num_rows
            if pending_rows >= group_rows:
                writer.write_table(pa.Table.from_batches(pending, schema))
                pending, pending_rows = [], 0
        if pending:
            writer.write_table(pa.Table.from_batches(pending, schema))
    return rows, schema


def _ints_fit_float64(text: pa.Array) -> bool:
    """True if every integer-looking value in the text column is exactly representable."""
    ints = pc.filter(text, pc.match_substring_regex(text, r"^[+-]?[0-9]+$"))
    try:
        bounds = pc.min_max(ints.cast(pa.int64())).as_py()
    except pa.ArrowInvalid:  # more digits than an int64 holds
        return False
    if bounds["min"] is None:
        return True
    return -_MAX_EXACT_FLOAT_INT <= bounds["min"] and bounds["max"] <= _MAX_EXACT_FLOAT_INT


def _widen_columns(
    path: Path,
    encoding: str,
    delimiter: str,
    block_size: int,
    inferred: pa.Schema,
    multiline: bool,
) -> dict[str, pa.DataType]:
    """The wider type for each column whose inferred type some later value does not fit.

    Re-reads every column as text and tries the cast to the type inferred from the first
    block, so the whole file is never held in memory. An integer column that only fails
    on non-integers becomes float64; anything else that fails becomes string.
    """
    as_text = {name: pa.string() for name in inferred.names}
    fails: set[str] = set()
    float_fails: set[str] = set()
    with _open_csv(path, encoding, delimiter, block_size, as_text, multiline) as reader:
        for batch in reader:
            for index, field in enumerate(inferred):
                if pa.types.is_string(field.type):
                    continue
                column = batch.column(index)
                if field.name not in fails:
                    try:
                        column.cast(field.type)
                    except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
                        fails.add(field.name)
                if not pa.types.is_integer(field.type) or field.name in float_fails:
                    continue
                # Checked on every batch, not just failing ones: widening must be lossless.
                if not _ints_fit_float64(column):
                    float_fails.add(field.name)
                elif field.name in fails:
                    try:
                        column.cast(pa.float64())
                    except pa.ArrowInvalid:
                        float_fails.add(field.name)
    int_columns = {field.name for field in inferred if pa.types.is_integer(field.type)}
    return {
        name: pa.float64() if name in int_columns and name not in float_fails else pa.string()
        for name in fails
    }


_SMALL_INTEGER = r"^(-?[1-9][0-9]{0,14}|0)$"  # at most 15 digits: a float64 holds it exactly


def _group_rows(columns: int) -> int:
    """The rows of one row group of a table of ``columns`` columns: a wide table gets fewer."""
    return min(_ROW_GROUP_ROWS, max(_MIN_GROUP_ROWS, _ROW_GROUP_CELLS // max(columns, 1)))


def _trimmed(values: pa.Array) -> tuple[pa.Array, pa.Array]:
    """``values`` (text, no nulls) without surrounding blanks, and which of them are then empty
    or a marker the reader reads as missing (``NA``, ``null``...)."""
    trimmed = pc.utf8_trim_whitespace(values)
    return trimmed, pc.is_in(trimmed, value_set=_NULL_TEXTS)


def _is_number(numbers: pa.Array, thousands: bool) -> bool:
    """Whether every one of ``numbers`` (trimmed text) is a number: ``_PLAIN_NUMBER``, or with
    ``thousands`` also ``THOUSANDS_NUMBER``."""
    found = pc.match_substring_regex(numbers, _PLAIN_NUMBER)
    if thousands:
        found = pc.or_(found, pc.match_substring_regex(numbers, THOUSANDS_NUMBER))
    return pc.all(found).as_py()


def _integers(numbers: pa.Array) -> pa.Array:
    """The whole numbers among ``numbers`` (trimmed text), as text without a plus sign or
    thousands separators."""
    whole = pc.filter(numbers, pc.invert(pc.match_substring_regex(numbers, _FLOAT_MARK)))
    return pc.replace_substring_regex(pc.replace_substring(whole, ",", ""), r"^\+", "")


def _scan_number_column(file: pq.ParquetFile, name: str, thousands: bool) -> pa.DataType | None:
    """The number type (int64, or float64 when a value has a fraction or an exponent) the text
    column ``name`` reads as, or None for a column that stays text (see ``_number_columns``)."""
    marked = number = fraction = False
    wide = False  # a whole number beyond what a float64 holds exactly
    for batch in file.iter_batches(batch_size=_ROW_GROUP_ROWS, columns=[name]):
        values = pc.drop_null(batch.column(0))
        if not len(values):
            continue
        trimmed, missing = _trimmed(values)
        numbers = pc.filter(trimmed, pc.invert(missing))
        marked = marked or pc.any(pc.not_equal(values, trimmed)).as_py()
        marked = marked or pc.any(pc.equal(trimmed, "?")).as_py()
        if len(numbers) and pc.all(pc.match_substring_regex(numbers, _SMALL_INTEGER)).as_py():
            number = True  # the usual column: whole numbers a float64 holds exactly
        elif len(numbers):
            if not _is_number(numbers, thousands):
                return None
            number = True
            marked = marked or thousands and pc.any(pc.match_substring(numbers, ",")).as_py()
            fraction = fraction or pc.any(pc.match_substring_regex(numbers, _FLOAT_MARK)).as_py()
            whole = _integers(numbers)
            try:
                bounds = pc.min_max(whole.cast(pa.int64())).as_py()
            except pa.ArrowInvalid:  # more digits than an int64 holds
                return None
            if bounds["min"] is not None and not (
                -_MAX_EXACT_FLOAT_INT <= bounds["min"] and bounds["max"] <= _MAX_EXACT_FLOAT_INT
            ):
                wide = True
    if not (marked and number) or (fraction and wide):
        return None
    return pa.float64() if fraction else pa.int64()


def _number_columns(parquet: Path, schema: pa.Schema, thousands: bool) -> dict[str, pa.DataType]:
    """The text columns of ``parquet`` whose values, trimmed of surrounding blanks, are all
    numbers (or missing: empty, ``NA``, ``null``, ``?``...), with the number type each reads as:
    int64, or float64 when a value has a fraction or an exponent. At least one value must show a
    thousands separator (``16,853``, ``1,234,567.5``, in a comma-delimited file only: elsewhere a
    comma may be a decimal one), blanks around it (``' 35'``, ``'12 '``) or be ``?``, and one
    must be a number, so ``0,123`` and other text stay text, as do numbers with a leading zero,
    whole numbers beyond int64, and whole numbers beyond what a float64 holds exactly in a column
    with fractions. The columns are scanned one at a time, so a table of many text columns is not
    read in full for the few that stay candidates."""
    found = {}
    with pq.ParquetFile(parquet) as file:
        for field in schema:
            if pa.types.is_string(field.type):
                dtype = _scan_number_column(file, field.name, thousands)
                if dtype is not None:
                    found[field.name] = dtype
    return found


def _to_number(column: pa.ChunkedArray | pa.Array, dtype: pa.DataType) -> pa.Array:
    """The text ``column`` as numbers: blanks trimmed, thousands separators dropped, and empty
    cells and missing markers as missing."""
    trimmed, missing = _trimmed(pc.fill_null(column, ""))
    cleaned = pc.replace_substring(trimmed, ",", "")
    if pa.types.is_integer(dtype):
        cleaned = pc.replace_substring_regex(cleaned, r"^\+", "")
    return pc.if_else(missing, pa.scalar(None, pa.string()), cleaned).cast(dtype)


def _read_numbers(parquet: Path, schema: pa.Schema, thousands: bool) -> pa.Schema:
    """Rewrite ``parquet`` with the text columns that hold numbers (see ``_number_columns``) as
    numbers; returns the schema of the result (``schema`` itself when there are none)."""
    found = _number_columns(parquet, schema, thousands)
    if not found:
        return schema
    typed = pa.schema([(f.name, found.get(f.name, f.type)) for f in schema])
    out = parquet.with_suffix(".numbers")
    try:
        with pq.ParquetFile(parquet) as file, pq.ParquetWriter(out, typed) as writer:
            for batch in file.iter_batches(batch_size=_group_rows(len(schema))):
                columns = [
                    _to_number(batch.column(i), found[f.name])
                    if f.name in found
                    else batch.column(i)
                    for i, f in enumerate(schema)
                ]
                writer.write_table(pa.Table.from_arrays(columns, schema=typed))
        out.replace(parquet)
    finally:
        out.unlink(missing_ok=True)
    return typed


def _convert(
    path: Path, out: Path, encoding: str, delimiter: str, block_size: int, multiline: bool
) -> tuple[int, pa.Schema]:
    """CSV to Parquet in one streaming pass; columns that hit a type mismatch are widened.

    pyarrow infers types from the first block, so a later value that does not fit makes
    the pass fail. Those columns are found and the pass is retried with them widened
    (integer to float64 when lossless, then string); each retry changes at least one column's type.
    """
    forced: dict[str, pa.DataType] = {}
    while True:
        inferred = None
        try:
            with _open_csv(path, encoding, delimiter, block_size, forced, multiline) as reader:
                inferred = reader.schema
                return _write_parquet(reader, unique_names(inferred.names), out)
        except pa.ArrowInvalid:
            if inferred is None:
                raise
            widened = _widen_columns(path, encoding, delimiter, block_size, inferred, multiline)
            if all(forced.get(name) == dtype for name, dtype in widened.items()):
                raise
            forced |= widened


def _convert_csv(
    path: Path, out: Path, encoding: str, delimiter: str, block_size: int, multiline: bool
) -> tuple[int, pa.Schema]:
    """``_convert``, read again with ``newlines_in_values`` when the first quoted line break is
    past the sample (the reader says so)."""
    try:
        return _convert(path, out, encoding, delimiter, block_size, multiline)
    except pa.ArrowInvalid as e:
        if multiline or "newlines_in_values" not in str(e):
            raise
        return _convert(path, out, encoding, delimiter, block_size, True)


_ROW_WIDTH = re.compile(r"Expected (\d+) columns, got (\d+)")


def _short_row(error: pa.ArrowInvalid) -> bool:
    """Whether the reader stopped at a row with fewer fields than the header."""
    found = _ROW_WIDTH.search(str(error))
    return found is not None and int(found[2]) < int(found[1])


def _pad_short_rows(path: Path, out: Path, encoding: str, delimiter: str, max_bytes: int) -> int:
    """Write the CSV again as UTF-8 to ``out`` with every row as wide as the header, and return
    how many rows were shorter. The header's trailing empty names are dropped (a spreadsheet's
    trailing separator), and with them the empty cells at the end of a row; a shorter row gets
    empty cells at its end, as a spreadsheet reads it. A row longer than the header is refused:
    where its extra cells belong cannot be told. Raises ``csv.Error`` for a file the csv module
    does not read strictly (an unterminated or stray quote). Raises ``ValueError`` once the
    padded file is past ``max_bytes``."""
    short = size = 0
    with (
        path.open(encoding=encoding, newline="") as source,
        out.open("w", encoding="utf-8", newline="") as target,
    ):
        # strict: an unterminated or stray quote is an error, not a cell read on to the end
        rows = csv.reader(source, delimiter=delimiter, strict=True)
        writer = csv.writer(target, delimiter=delimiter)
        header = next(rows)
        while header and not header[-1].strip():
            header.pop()
        width = len(header)
        writer.writerow(header)
        for row in rows:
            while len(row) > width and not row[-1].strip():
                row.pop()
            if len(row) > width:  # in the reader's words, which the refusal shows
                raise IngestError(
                    f"could not parse the CSV: Expected {width} columns, got {len(row)} "
                    f"(line {rows.line_num})"
                )
            if row and len(row) < width:
                short += 1
                row += [""] * (width - len(row))
            size += _row_bytes(row)
            if size > max_bytes:
                raise ValueError("too large once unpacked")
            writer.writerow(row)
    return short


def _json_form(path: Path) -> str | None:
    """``"array"`` for a JSON array of objects or lists (``[`` then ``{`` or ``[``), ``"lines"``
    for JSON Lines (``{`` and a first line that parses), else None (a CSV). Judged on a leading
    sample, so a CSV whose first cell starts with a bracket stays a CSV. The sample is read with
    any byte that is not UTF-8 replaced: such a file is still JSON, refused as not UTF-8 (JSON
    text is UTF-8), not read as a CSV of its brackets."""
    with path.open("rb") as f:
        sample = f.read(_SAMPLE_SIZE)
    decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
    text = decoder.decode(sample, len(sample) < _SAMPLE_SIZE).lstrip()
    if text.startswith("["):
        return "array" if text[1:].lstrip()[:1] in ("{", "[") else None
    if text.startswith("{"):
        first, ended, _ = text.partition("\n")
        if not ended and len(sample) == _SAMPLE_SIZE:  # a longer first line: judged by its start
            return "lines" if first[1:].lstrip().startswith('"') else None
        try:
            return "lines" if isinstance(json.loads(first), dict) else None
        except RecursionError:  # an object nested too deeply: JSON Lines, refused when read
            return "lines"
        except ValueError:
            return None
    return None


def _json_records(path: Path, form: str) -> Iterator[dict]:
    """The objects of a JSON array or of JSON Lines (blank lines skipped)."""
    if form == "array":
        if path.stat().st_size > JSON_ARRAY_MAX_BYTES:
            raise IngestError(
                f"the JSON array is over {JSON_ARRAY_MAX_BYTES // 2**20} MB; save it as JSON Lines "
                "(one object per line) or as CSV"
            )
        try:
            with path.open(encoding="utf-8-sig") as f:
                records = json.load(f)
        except UnicodeDecodeError:
            raise IngestError(_JSON_NOT_UTF8) from None
        except (ValueError, RecursionError) as e:
            raise IngestError(f"could not parse the JSON: {_json_error(e)}") from None
        for record in records:
            if not isinstance(record, dict):
                raise IngestError(
                    "could not parse the JSON: the array holds a value that is no object"
                )
            yield record
        return
    for number, line in _utf8_lines(path):
        if not line.strip():
            continue
        try:
            record = json.loads(line.rstrip("\r\n"))  # the column on its own line
        except (ValueError, RecursionError) as e:
            raise IngestError(f"could not parse the JSON: {_json_error(e, number)}") from None
        if not isinstance(record, dict):
            raise IngestError(f"could not parse the JSON: line {number} is no object")
        yield record


def _utf8_lines(path: Path) -> Iterator[tuple[int, str]]:
    """The numbered lines of a JSON Lines file; a byte that is not UTF-8 refuses it (the file is
    decoded a block ahead, so no line is named)."""
    with path.open(encoding="utf-8-sig") as f:
        try:
            for number in itertools.count(1):
                line = f.readline(JSON_ARRAY_MAX_BYTES + 1)
                if not line:
                    return
                if len(line) > JSON_ARRAY_MAX_BYTES:
                    raise IngestError(
                        f"could not parse the JSON: line {number} is over "
                        f"{JSON_ARRAY_MAX_BYTES:,} characters; write one object per line"
                    )
                yield number, line
        except UnicodeDecodeError:
            raise IngestError(_JSON_NOT_UTF8) from None


def _json_error(error: Exception, line: int | None = None) -> str:
    """The decoder's complaint and where it is: a line and a column, never the text (which is
    data). ``line`` is the line of JSON Lines; in an array the decoder gives the line."""
    if isinstance(error, RecursionError):
        what, column = "nested too deeply", None
    else:
        what, column = getattr(error, "msg", "not JSON"), getattr(error, "colno", None)
        if line is None:
            line = getattr(error, "lineno", None)
    where = "" if line is None else f"line {line}" + ("" if column is None else f" column {column}")
    return f"{where}: {what}" if where else what


def _json_kind(value) -> str | None:
    if value is None or value == "":  # an empty string is missing, as an empty CSV cell
        return None
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int" if -(2**63) <= value < 2**63 else "text"
    if isinstance(value, float):
        return "float"
    return "text"  # a string, a list or an object


def _json_types(kinds: set[str]) -> pa.DataType:
    """The column type for the kinds of value it holds: numbers stay numbers, true/false a
    bool, anything else (strings, lists, objects, a mix) text."""
    if kinds <= {"int"} and kinds:
        return pa.int64()
    if kinds <= {"int", "float"} and kinds:
        return pa.float64()
    if kinds == {"bool"}:
        return pa.bool_()
    return pa.string()


def _json_cell(value, dtype: pa.DataType):
    if value is None or value == "":
        return None
    if not pa.types.is_string(dtype):
        return value
    if isinstance(value, str):
        return value
    # a list or an object as its compact JSON text (a list of numbers reads as one); a number or
    # true/false among text as its JSON text
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _keyed_rows(record: dict) -> bool:
    """Whether a lone object holds rows keyed by an id (``{"7": [...], "12": [...]}``): two keys
    or more, every key a whole number and every value a list or an object. Named keys are
    columns: one row of lists is a row to predict as well."""
    return (
        len(record) >= 2
        and all(key.strip().isdigit() for key in record)
        and all(isinstance(value, (list, dict)) for value in record.values())
    )


def _convert_json(path: Path, out: Path, form: str, max_bytes: int) -> tuple[int, pa.Schema]:
    """JSON (an array of objects, or JSON Lines) to Parquet: a column for each top-level key, in
    the order first seen. Read twice, once for the keys and their types and once to write, so
    JSON Lines is never held whole."""
    kinds: dict[str, set[str]] = {}
    first, count = None, 0
    for record in _json_records(path, form):
        count += 1
        first = record if count == 1 else first
        for key, value in record.items():
            found = kinds.setdefault(key, set())
            if (kind := _json_kind(value)) is not None:
                found.add(kind)
        if len(kinds) > JSON_MAX_COLUMNS:
            raise IngestError(f"the JSON has more than {JSON_MAX_COLUMNS:,} keys")
        # A CSV of this table would take a byte a cell at least; objects that share few keys
        # make a table far larger than their file.
        if count * len(kinds) > max_bytes:
            raise ValueError("too large once unpacked")
    if count == 1 and _keyed_rows(first):
        raise IngestError(
            f"the JSON is one object whose {len(first)} values are lists or objects, one for each "
            "id: it would be one row of that many columns. Write one object per "
            'row instead: JSON Lines (an object such as {"id": 1, "values": [...]} on each '
            "line) or an array of such objects"
        )
    keys = list(kinds)
    names = unique_names(keys)
    schema = pa.schema(
        [(name, _json_types(kinds[key])) for name, key in zip(names, keys, strict=True)]
    )
    rows = 0
    chunk_rows = min(_JSON_ROWS, max(1, _ROW_GROUP_CELLS // max(1, len(keys))))
    with pq.ParquetWriter(out, schema) as writer:
        chunk: list[dict] = []
        for record in itertools.chain(_json_records(path, form), [None]):
            if record is not None:
                chunk.append(record)
            if chunk and (record is None or len(chunk) >= chunk_rows):
                columns = [
                    pa.array([_json_cell(r.get(key), f.type) for r in chunk], type=f.type)
                    for key, f in zip(keys, schema, strict=True)
                ]
                writer.write_table(pa.Table.from_arrays(columns, schema=schema))
                rows += len(chunk)
                chunk = []
    return rows, schema


def _binary_form(path: Path) -> str | None:
    """``"parquet"``, ``"excel"`` or ``"documents"`` (a ZIP that is no Office file) for a file of
    one of those, told by its content, else None (a file read as text)."""
    with path.open("rb") as f:
        head = f.read(len(_OLE_MAGIC))
        if head == _OLE_MAGIC:
            raise IngestError(
                "an .xls file, or an Excel file with a password, cannot be read; save it as .xlsx "
                "without a password"
            )
        if head.startswith(_PARQUET_MAGIC) and path.stat().st_size >= 3 * len(_PARQUET_MAGIC):
            f.seek(-len(_PARQUET_MAGIC), 2)
            return "parquet" if f.read() == _PARQUET_MAGIC else None
    if head.startswith(_EMPTY_ZIP_MAGIC):
        raise IngestError("the zip file has no files")
    if not head.startswith(_ZIP_MAGIC):
        return None
    try:
        documents.check_directory(path)
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            office = "xl/workbook.xml" in names or "[Content_Types].xml" in names
            pictures = not office and images.is_images([n for n, _ in documents._entries(archive)])
    except documents.DocumentsError as e:
        raise IngestError(str(e)) from None
    except Exception as e:  # BadZipFile, or a name that is not the UTF-8 it says it is
        if isinstance(e, OSError) and e.errno:
            raise
        raise IngestError("could not read the zip file: it is damaged or cut short") from e
    if "xl/workbook.xml" in names:
        return "excel"
    if "[Content_Types].xml" in names:  # one Word or PowerPoint file, not an archive of them
        raise IngestError("the zip file is not an Excel workbook (.xlsx or .xlsm)")
    return "images" if pictures else "documents"


def _plain_type(dtype: pa.DataType) -> pa.DataType:
    """The type of the column a Parquet column of ``dtype`` is stored as: one of those an upload
    of CSV or JSON has."""
    if isinstance(dtype, pa.ExtensionType):
        return (
            pa.string() if dtype.extension_name == "arrow.uuid" else _plain_type(dtype.storage_type)
        )
    if pa.types.is_dictionary(dtype):
        return _plain_type(dtype.value_type)
    if pa.types.is_uint64(dtype) or pa.types.is_timestamp(dtype) or pa.types.is_time(dtype):
        return dtype
    if pa.types.is_integer(dtype) or pa.types.is_duration(dtype):
        return pa.int64()
    if pa.types.is_floating(dtype) or pa.types.is_decimal(dtype):
        return pa.float64()
    if pa.types.is_boolean(dtype):
        return pa.bool_()
    if pa.types.is_date(dtype):
        return pa.date32()
    return pa.string()  # text, bytes of text, nothing at all, and lists and objects


def _decoded_bytes(column: pa.Array) -> int:
    """About what ``column`` holds once its dictionaries are decoded, worked out without
    decoding them."""
    dtype = column.type
    if isinstance(dtype, pa.ExtensionType):
        return _decoded_bytes(column.storage)
    if pa.types.is_dictionary(dtype):
        values = column.dictionary
        if not len(values):
            return column.nbytes
        try:
            lengths = pc.binary_length(values)
        except pa.ArrowNotImplementedError:  # not text or bytes: values of one width
            return len(column) * (values.nbytes // len(values))
        return (pc.sum(pc.take(lengths, column.indices)).as_py() or 0) + 4 * len(column)
    if pa.types.is_struct(dtype):
        return sum(_decoded_bytes(column.field(i)) for i in range(dtype.num_fields))
    if pa.types.is_map(dtype):  # (Arrow cannot flatten one whose keys are dictionaries)
        return _decoded_bytes(column.keys) + _decoded_bytes(column.items) + 4 * len(column)
    if pa.types.is_list(dtype) or pa.types.is_large_list(dtype):
        return _decoded_bytes(column.flatten()) + 4 * len(column)
    return column.nbytes


def _check_dates(column: pa.Array, name: str) -> None:
    """Refuse a date or a time outside the years a date holds: it would be stored and then fail
    every later read of the dataset."""
    if pa.types.is_date32(column.type):
        values, (low, high) = column.cast(pa.int32()), _DATE_DAYS
    else:
        scale = 86_400 * _UNITS_A_SECOND[column.type.unit]
        values = column.cast(pa.int64())
        low, high = _DATE_DAYS[0] * scale, (_DATE_DAYS[1] + 1) * scale - 1
    found = pc.min_max(values).as_py()
    if found["min"] is not None and not (low <= found["min"] and found["max"] <= high):
        raise IngestError(f"column {name!r} has a date outside the years 1 to 9999")


def _plain_column(column: pa.Array, name: str) -> pa.Array:
    """``column`` as ``_plain_type`` of its type: a list or an object as its JSON text, and an
    empty text as missing, as an empty CSV cell."""
    if isinstance(column, pa.ExtensionArray):
        if column.type.extension_name == "arrow.uuid":
            values = [None if v is None else str(v) for v in column.to_pylist()]
            return pa.array(values, pa.string())
        column = column.storage
    if pa.types.is_dictionary(column.type):
        return _plain_column(column.dictionary_decode(), name)
    if pa.types.is_nested(column.type):  # one row's objects at a time
        return pa.array([_json_text(column[i].as_py()) for i in range(len(column))], pa.string())
    target = _plain_type(column.type)
    if column.type != target:
        try:
            # a decimal of more digits than a float holds is rounded, as a CSV number is
            column = column.cast(target, safe=not pa.types.is_decimal(column.type))
        except pa.ArrowInvalid:
            if pa.types.is_string(target):
                raise IngestError(
                    f"column {name!r} contains text that is not valid UTF-8"
                ) from None
            raise
    if pa.types.is_string(target):
        column = pc.if_else(pc.equal(column, ""), pa.scalar(None, target), column)
    elif pa.types.is_date32(target) or pa.types.is_timestamp(target):
        _check_dates(column, name)
    return column


def _name_bytes(dtype: pa.DataType) -> list[int]:
    """For each column of the file under a field of ``dtype``, the bytes the names of the struct
    fields above it take in the JSON text of one value."""
    if isinstance(dtype, pa.BaseExtensionType):
        dtype = dtype.storage_type
    if pa.types.is_struct(dtype):
        return [
            len(json.dumps(field.name, ensure_ascii=False).encode()) + 2 + below
            for field in dtype
            for below in _name_bytes(field.type)
        ]
    if pa.types.is_map(dtype):
        return _name_bytes(dtype.key_type) + _name_bytes(dtype.item_type)
    if pa.types.is_nested(dtype):  # a list
        return _name_bytes(dtype.value_type)
    return [0]


def _row_values(column: pa.Array) -> np.ndarray:
    """How many values each row of ``column`` holds, those inside its lists and structs
    included: each is a Python object while the row becomes JSON text."""
    dtype = column.type
    counts = np.ones(len(column), np.int64)
    if pa.types.is_struct(dtype):
        for k in range(dtype.num_fields):
            counts += _row_values(column.field(k))
    elif pa.types.is_nested(dtype):
        if pa.types.is_fixed_size_list(dtype):
            offsets = (np.arange(len(column) + 1) + column.offset) * dtype.list_size
        else:
            offsets = column.offsets.to_numpy()
        inside = np.concatenate([[0], np.cumsum(_row_values(column.values))])
        counts += inside[offsets[1:]] - inside[offsets[:-1]]
    return counts


def _check_parquet_size(source: pq.ParquetFile, max_bytes: int) -> tuple[int, list[str]]:
    """Refuse a file whose own account of itself is over ``max_bytes``, before any of it is read:
    the values of a list, which the rows do not bound, are counted here. Returns the rows to read
    at once, and the text columns to read as dictionaries, so that their size is known before
    they are decoded."""
    meta, columns = source.metadata, source.schema
    widths = [
        columns.column(i).length
        if columns.column(i).physical_type == "FIXED_LEN_BYTE_ARRAY"
        else _PHYSICAL_BYTES.get(columns.column(i).physical_type, 4)
        for i in range(len(columns))
    ]
    # the names of the fields of a struct are written again for every value of its JSON text
    names = [n for field in source.schema_arrow for n in _name_bytes(field.type)]
    repeated = [columns.column(i).max_repetition_level > 0 for i in range(len(columns))]
    total, batch_rows, delta = 0, _PARQUET_BATCH_ROWS, set()
    for group in map(meta.row_group, range(meta.num_row_groups)):
        prefixed = 0  # the bytes of the chunks that store a text as its difference from the last
        for i, (width, name) in enumerate(zip(widths, names, strict=True)):
            chunk = group.column(i)
            size = chunk.total_uncompressed_size
            total += max(size, chunk.num_values * width) + chunk.num_values * name
            if any(encoding.startswith("DELTA_") for encoding in chunk.encodings):
                delta.add(i)  # Arrow does not read these as dictionaries
            if "DELTA_BYTE_ARRAY" in chunk.encodings:
                prefixed += size
                if repeated[i]:  # the rows do not bound the values of a list
                    total += chunk.num_values * size
        if prefixed:  # one value can be as long as its whole chunk: this many rows at once
            batch_rows = min(batch_rows, _DELTA_BATCH_ROWS, max(1, max_bytes // prefixed))
    if total > max_bytes:
        raise _TooLarge
    texts = [
        columns.column(i).path
        for i in range(len(columns))
        if columns.column(i).physical_type == "BYTE_ARRAY" and i not in delta
    ]
    return batch_rows, texts


def _joined(batches: Iterable[pa.RecordBatch]) -> Iterator[pa.RecordBatch]:
    """``batches`` of a few rows each as larger ones: turning every one into what is stored
    takes far longer than reading it."""
    held: list[pa.RecordBatch] = []
    rows, size = 0, 0
    for batch in batches:
        held.append(batch)
        rows += batch.num_rows
        size += batch.nbytes
        if rows >= _PARQUET_BATCH_ROWS or size >= _JOINED_BYTES:
            yield from pa.Table.from_batches(held).combine_chunks().to_batches()
            held, rows, size = [], 0, 0
    if held:
        yield from pa.Table.from_batches(held).combine_chunks().to_batches()


def _write_plain(
    source: pq.ParquetFile, out: Path, max_bytes: int, batch_rows: int
) -> tuple[int, pa.Schema]:
    fields = [
        (i, field)
        for i, field in enumerate(source.schema_arrow)
        if not _INDEX_COLUMN.fullmatch(field.name)
    ]
    names = unique_names([field.name for _, field in fields])
    dropped = set(range(len(source.schema_arrow))) - {i for i, _ in fields}
    schema = pa.schema([(n, _plain_type(f.type)) for n, (_, f) in zip(names, fields, strict=True)])
    rows, decoded = 0, 0
    pending: list[pa.RecordBatch] = []
    pending_rows, group_rows = 0, _group_rows(len(names))
    with pq.ParquetWriter(out, schema) as writer:
        # Arrow cannot join nested texts read as dictionaries across two row groups, so a file
        # of nested columns is read one group at a time
        groups = range(source.metadata.num_row_groups)
        nested = any(pa.types.is_nested(field.type) for field in source.schema_arrow)
        batches = itertools.chain.from_iterable(
            source.iter_batches(batch_rows, row_groups=part, use_threads=False)
            for part in ([[group] for group in groups] if nested else [groups])
        )
        if batch_rows < _DELTA_BATCH_ROWS and not nested:
            batches = _joined(batches)
        for batch in batches:
            # checked before the dictionaries are decoded and the lists become text
            # A dropped column is never decoded: one read as a dictionary costs no more than the
            # file's account of it, which is checked already (and every batch holds all of it).
            read = (batch.column(i) for i in dropped)
            decoded += sum(c.nbytes for c in read if not pa.types.is_dictionary(c.type))
            if decoded + sum(_decoded_bytes(batch.column(i)) for i, _ in fields) > max_bytes:
                raise _TooLarge
            for i, field in fields:
                if (
                    pa.types.is_nested(field.type)
                    and not isinstance(field.type, pa.BaseExtensionType)
                    and _row_values(batch.column(i)).max(initial=0) > max_bytes // _VALUE_BYTES
                ):
                    raise _TooLarge
            columns = [
                _plain_column(batch.column(i), n) for n, (i, _) in zip(names, fields, strict=True)
            ]
            plain = pa.RecordBatch.from_arrays(columns, schema=schema)
            rows += plain.num_rows
            decoded += plain.nbytes
            if decoded > max_bytes:
                raise _TooLarge
            pending.append(plain)
            pending_rows += plain.num_rows
            if pending_rows >= group_rows:
                writer.write_table(pa.Table.from_batches(pending, schema))
                pending, pending_rows = [], 0
        if pending:
            writer.write_table(pa.Table.from_batches(pending, schema))
    return rows, schema


def _convert_parquet(path: Path, out: Path, max_bytes: int) -> tuple[int, pa.Schema]:
    """Parquet to the Parquet an upload is stored as; ``max_bytes`` bounds the decoded size, which
    the size of the file does not."""
    try:
        with pq.ParquetFile(path) as source:
            batch_rows, texts = _check_parquet_size(source, max_bytes)
        with pq.ParquetFile(path, read_dictionary=texts) as source:
            return _write_plain(source, out, max_bytes, batch_rows)
    except _TooLarge:
        raise ValueError("too large once unpacked") from None
    except (IngestError, MemoryError):
        raise
    except Exception as e:  # Arrow and the conversion raise many types on a damaged file
        if isinstance(e, OSError) and e.errno:  # the disk, not the file
            raise
        raise IngestError("could not read the Parquet file") from e


def _cell_text(value) -> str:
    """A cell of a worksheet as the text of a CSV cell; an error (``#DIV/0!``) is missing."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return "" if value in ERROR_CODES else value
    if isinstance(value, datetime.datetime):  # a date cell is a datetime at midnight
        if value.time() == datetime.time.min:
            return value.date().isoformat()
        return value.isoformat(" ")
    return str(value)


def _row_bytes(cells: list[str]) -> int:
    """The bytes of a row as CSV, not its characters: Japanese text takes three each."""
    return sum(len(c) if c.isascii() else len(c.encode()) for c in cells) + len(cells)


def _filled_rows(rows: Iterable[tuple], max_bytes: int) -> Iterator[tuple[int, list[str], bool]]:
    """The rows of a worksheet that hold anything: the row number, its cells as text without the
    empty ones at its end, and whether none of them is a number or a date."""
    size = 0
    for number, row in enumerate(rows, start=1):
        if number > _SHEET_MAX_ROWS:
            raise IngestError("could not read the Excel file: more rows than a sheet holds")
        cells = [_cell_text(value) for value in row]
        size += _row_bytes(cells)
        if size > max_bytes:
            raise _TooLarge
        while cells and not cells[-1].strip():
            cells.pop()
        if cells:
            yield number, cells, all(value is None or isinstance(value, str) for value in row)


def _title_rows(first: list[tuple[int, list[str], bool]]) -> int:
    """How many of the ``first`` rows are a title above the header: one row of one cell in the
    first column, or up to ``_TITLE_ROWS`` of them with an empty row among or under them (rows
    that follow each other are more likely a column of data), then a row of two cells or more
    that are all text. Anything else is read from the first row, and refused where a later row
    is wider."""
    for index, (_, cells, text) in enumerate(first):
        if len(cells) > 1:
            numbers = [number for number, _, _ in first[: index + 1]]
            apart = index == 1 or numbers[-1] - numbers[0] > index  # an empty row was left out
            clear = (
                index <= _TITLE_ROWS
                and apart
                and text
                and sum(bool(cell.strip()) for cell in cells) > 1
            )
            return index if clear else 0
    return 0  # a table of one column


def _write_sheet(rows: Iterable[tuple], out: Path, max_bytes: int) -> bool:
    """Write the rows of a worksheet as CSV, the first that holds anything as the header, after
    any title (see ``_title_rows``), and return whether a cell holds a line break. Empty rows are
    skipped."""
    filled = _filled_rows(rows, max_bytes)
    first = list(itertools.islice(filled, _TITLE_ROWS + 1))
    width, multiline, size = None, False, 0
    with out.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target)
        for number, cells, _ in itertools.chain(first[_title_rows(first) :], filled):
            if width is None:
                width = len(cells)
            elif len(cells) > width:
                raise IngestError(
                    f"could not read the Excel file: row {number} has a value past the last "
                    "column name"
                )
            multiline = multiline or any("\n" in cell or "\r" in cell for cell in cells)
            padding = width - len(cells)
            size += _row_bytes(cells) + padding
            if size > max_bytes:
                raise _TooLarge
            writer.writerow(cells + [""] * padding)
    if width is None:
        raise IngestError("no data rows")
    return multiline


def _sheet_to_csv(path: Path, out: Path, max_bytes: int) -> bool:
    """The first worksheet of an Excel workbook as CSV (see ``_write_sheet``), a formula as the
    value saved with it. ``max_bytes`` bounds the unpacked workbook and the CSV."""
    try:
        workbook.check_workbook(path, max_bytes)
        # given as a file: openpyxl refuses a path without an Excel suffix
        with path.open("rb") as f:
            book = openpyxl.load_workbook(f, read_only=True, data_only=True, keep_links=False)
            try:
                sheet = book.worksheets[0]
                sheet.reset_dimensions()  # some writers record a wrong one, which cuts the rows
                return _write_sheet(sheet.iter_rows(values_only=True), out, max_bytes)
            finally:
                book.close()
    except (_TooLarge, workbook.WorkbookTooLarge):
        raise ValueError("too large once unpacked") from None
    except workbook.WorkbookError as e:
        raise IngestError(f"could not read the Excel file: {e}") from None
    except (IngestError, MemoryError):
        raise
    except Exception as e:  # openpyxl raises many types on a damaged workbook
        if isinstance(e, OSError) and e.errno:
            raise
        raise IngestError("could not read the Excel file: it is damaged or cut short") from e


def _document_text(data: bytes) -> str | None:
    """A text file of a ZIP of documents, in one of the encodings a CSV may have."""
    try:
        return _detect_encoding(data, True)[1]
    except IngestError:
        return None


def _convert_documents(path: Path, out: Path, work: Path, max_bytes: int) -> tuple[int, pa.Schema]:
    try:
        return documents.convert(path, out, work, max_bytes, _document_text)
    except documents.TooLarge:
        raise ValueError("too large once unpacked") from None
    except documents.DocumentsError as e:
        raise IngestError(str(e)) from None


def skipped_documents(storage: Storage, dataset: Dataset) -> dict[str, int]:
    """The files of a ZIP of documents that are not in ``dataset``, counted by reason."""
    with storage.open_read(dataset.key) as f:
        return documents.skipped(f)


def ingest_csv[T](
    storage: Storage,
    conn: sqlite3.Connection,
    project_id: str,
    name: str,
    type: DatasetType,
    stream: BinaryIO,
    *,
    max_bytes: int = 2**30,
    tmp_dir: Path | None = None,
    block_size: int = _BLOCK_SIZE,
    on_images: Callable[[Path], T] | None = None,
    source: dict | None = None,
) -> Dataset | T:
    """Convert an uploaded CSV, JSON array of objects, JSON Lines, Parquet or Excel file, or a
    ZIP of documents, as it is or compressed with gzip, to Parquet in storage and record it as a
    dataset (see ``_binary_form`` and ``_json_form`` for how they are told apart).

    The upload is streamed to a scratch file (under ``tmp_dir``, default the system temp
    dir), then converted block by block, so memory stays bounded by ``block_size``. Raises
    ``ValueError("too large")`` past ``max_bytes`` (``"too large once unpacked"`` for a gzip
    file, a Parquet file, a workbook or a ZIP that only what it holds takes past it) and
    ``IngestError`` for an unreadable file.
    Nothing is left in storage or the database unless the dataset is fully recorded.

    A ZIP of images takes too long to be read here: it is handed to ``on_images``, whose answer
    is returned, and refused without it.
    """
    service.require_project(conn, project_id)
    with tempfile.TemporaryDirectory(dir=tmp_dir) as work:
        raw, parquet = Path(work) / "upload.csv", Path(work) / "data.parquet"
        _spool(stream, raw, max_bytes)
        _gunzip(raw, max_bytes)
        kind = _binary_form(raw)
        if kind == "images":
            if on_images is None:
                raise IngestError(
                    "a zip file of images is uploaded on the datasets screen or with the REST API"
                )
            return on_images(raw)
        if kind == "documents":
            n_rows, schema = _convert_documents(raw, parquet, Path(work), max_bytes)
            return _register(storage, conn, project_id, name, type, parquet, n_rows, schema, source)
        if kind == "parquet" or (kind is None and (form := _json_form(raw)) is not None):
            if kind == "parquet":
                n_rows, schema = _convert_parquet(raw, parquet, max_bytes)
            else:
                n_rows, schema = _convert_json(raw, parquet, form, max_bytes)
            if n_rows == 0 or not len(schema):
                raise IngestError("no data rows")
            return _register(storage, conn, project_id, name, type, parquet, n_rows, schema, source)
        if kind == "excel":  # read as the CSV of its first sheet
            sheet = Path(work) / "sheet.csv"
            multiline = _sheet_to_csv(raw, sheet, max_bytes)
            raw, encoding, delimiter = sheet, "utf-8", ","
        else:
            encoding, delimiter, multiline = _inspect(raw)
        try:
            try:
                n_rows, schema = _convert_csv(
                    raw, parquet, encoding, delimiter, block_size, multiline
                )
            except pa.ArrowInvalid as e:
                if not _short_row(e):
                    raise
                padded = Path(work) / "padded.csv"
                try:
                    short = _pad_short_rows(raw, padded, encoding, delimiter, max_bytes)
                except csv.Error:  # not a file padding reads (an open quote): the first refusal
                    raise e from None
                log.info("%d rows had fewer fields than the header; padded", short)
                n_rows, schema = _convert_csv(
                    padded, parquet, "utf-8", delimiter, block_size, multiline
                )
            # in a comma-delimited file 12,500 is 12500; elsewhere a comma may be a decimal one
            schema = _read_numbers(parquet, schema, delimiter == ",")
        except (pa.ArrowInvalid, UnicodeDecodeError) as e:
            if str(e).startswith("straddling object"):  # pyarrow: a row longer than it can read
                raise IngestError(
                    "a row of the CSV is too long to read (over about 1 MB): shorten its "
                    "longest cell, or close a quotation mark left open"
                ) from e
            raise IngestError(f"could not parse the CSV: {e}") from e
        if n_rows == 0:
            raise IngestError("no data rows")
        return _register(storage, conn, project_id, name, type, parquet, n_rows, schema, source)


def _register(
    storage: Storage,
    conn: sqlite3.Connection,
    project_id: str,
    name: str,
    type: DatasetType,
    parquet: Path,
    n_rows: int,
    schema: pa.Schema,
    source: dict | None = None,
) -> Dataset:
    """Store the Parquet file, then record the dataset; the object is removed if that fails."""
    dataset_id = service.reserve_dataset_id(conn)
    key = f"projects/{project_id}/datasets/{dataset_id}/data.parquet"
    with parquet.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
        f.seek(0)
        storage.put(key, f)
    try:
        return service.add_dataset(
            conn,
            project_id,
            name,
            type,
            n_rows,
            len(schema),
            [(field.name, str(field.type)) for field in schema],
            key,
            dataset_id,
            digest=digest,
            source=source,
        )
    except BaseException:
        try:
            storage.delete(key)
        except Exception:
            # Never mask the original error (a JobAbort must stay a JobAbort).
            log.exception("could not remove the object %s", key)
        raise


def register_table(
    storage: Storage,
    conn: sqlite3.Connection,
    project_id: str,
    name: str,
    type: DatasetType,
    parquet: Path,
    *,
    source: dict | None = None,
) -> Dataset:
    """Store a Parquet file made by a job as a dataset (all or nothing, as an upload)."""
    meta = pq.read_metadata(parquet)
    schema = meta.schema.to_arrow_schema()
    return _register(storage, conn, project_id, name, type, parquet, meta.num_rows, schema, source)


def _frame_schema(frame: pd.DataFrame, fallback_types: dict[str, pa.DataType]) -> pa.Schema:
    """The frame's Arrow schema; a column holding only missing values takes its fallback type."""
    fields = []
    for field in pa.Schema.from_pandas(frame, preserve_index=False):
        dtype = (
            fallback_types.get(field.name, field.type)
            if pa.types.is_null(field.type)
            else field.type
        )
        fields.append(pa.field(field.name, pa.string() if dtype == pa.large_string() else dtype))
    return pa.schema(fields)


def _with_json_text(frame: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """The frame with each of ``columns`` as the compact JSON text of its cells (missing stays
    missing), as ``_json_cell`` writes a list or an object of a JSON upload."""
    if not columns:
        return frame
    frame = frame.copy()
    for name in columns:  # set one by one: any name, "self" too
        frame[name] = frame[name].map(_json_text)
    return frame


def _json_text(value) -> str | None:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    return json.dumps(_plain(value), separators=(",", ":"), ensure_ascii=False, default=str)


def _plain(value):
    """``value`` with numpy arrays and numbers as Python ones and a missing number (NaN) as
    ``None``, which JSON writes as ``null``, the missing number of a list; a value JSON has no
    form for (a date, a decimal) is written as its text."""
    if isinstance(value, np.ndarray):
        value = value.tolist()
    elif isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and np.isnan(value):
        return None
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return value


def ingest_batches(
    storage: Storage,
    conn: sqlite3.Connection,
    project_id: str,
    name: str,
    type: DatasetType,
    batches: Iterable[pd.DataFrame],
    *,
    fallback_types: dict[str, pa.DataType] | None = None,
    tmp_dir: Path | None = None,
    source: dict | None = None,
) -> Dataset:
    """Record frames, written one at a time to a Parquet file, as a dataset.

    The column types are inferred from the first frame; a column with only missing values there
    takes its type from ``fallback_types`` (a later frame may hold values for it). A column of
    lists or objects (a module's output) is stored as their compact JSON text, as a JSON upload
    stores them, so that it is read as one: a list of numbers as such. Raises
    ``IngestError`` when there are no rows. Whatever ``batches`` raises propagates; nothing is
    left in storage or the database unless the dataset is fully recorded.
    """
    service.require_project(conn, project_id)
    with tempfile.TemporaryDirectory(dir=tmp_dir) as work:
        parquet = Path(work) / "data.parquet"
        n_rows = 0
        schema = writer = None
        try:
            for frame in batches:
                if writer is None:
                    schema = _frame_schema(frame, fallback_types or {})
                    nested = [f.name for f in schema if pa.types.is_nested(f.type)]
                    schema = pa.schema(
                        pa.field(f.name, pa.string()) if f.name in nested else f for f in schema
                    )
                    writer = pq.ParquetWriter(parquet, schema)
                frame = _with_json_text(frame, nested)
                writer.write_table(pa.Table.from_pandas(frame, schema=schema, preserve_index=False))
                n_rows += len(frame)
        finally:
            if writer is not None:
                writer.close()
        if n_rows == 0:
            raise IngestError("no data rows")
        return _register(storage, conn, project_id, name, type, parquet, n_rows, schema, source)


def read_schema(storage: Storage, dataset: Dataset) -> pa.Schema:
    with storage.open_read(dataset.key) as f:
        return pq.ParquetFile(f).schema_arrow


_NULLABLE = {
    **{
        getattr(pa, name)(): dtype
        for name, dtype in [
            ("int8", pd.Int8Dtype()),
            ("int16", pd.Int16Dtype()),
            ("int32", pd.Int32Dtype()),
            ("int64", pd.Int64Dtype()),
            ("uint8", pd.UInt8Dtype()),
            ("uint16", pd.UInt16Dtype()),
            ("uint32", pd.UInt32Dtype()),
            ("uint64", pd.UInt64Dtype()),
        ]
    },
    pa.bool_(): pd.BooleanDtype(),
}


def read_dataset(
    storage: Storage,
    dataset: Dataset,
    columns: list[str] | None = None,
    *,
    nullable_dtypes: bool = False,
) -> pd.DataFrame:
    """The dataset as a frame. Integer and boolean columns become pandas nullable dtypes when
    ``nullable_dtypes`` is set, so that gaps neither turn integers into floats (losing digits
    above 2**53) nor booleans into objects."""
    with storage.open_read(dataset.key) as f:
        table = pq.ParquetFile(f).read(columns=columns)
    return table.to_pandas(types_mapper=_NULLABLE.get if nullable_dtypes else None)


def read_dataset_sample(
    storage: Storage,
    dataset: Dataset,
    max_rows: int = 200_000,
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """The first ``max_rows`` rows of the dataset (all of them if it is smaller), read from the
    start of the file without loading the rest: deterministic, and bounded by ``max_rows``."""
    batches: list[pa.RecordBatch] = []
    rows = 0
    with storage.open_read(dataset.key) as f:
        batch_rows = min(max_rows, _EXPORT_BATCH_ROWS)
        for batch in pq.ParquetFile(f).iter_batches(batch_size=batch_rows, columns=columns):
            batches.append(batch)
            rows += batch.num_rows
            if rows >= max_rows:
                break
    if not batches:  # a file without rows: the full read is empty too
        return read_dataset(storage, dataset, columns)
    return pa.Table.from_batches(batches).slice(0, max_rows).to_pandas()


def _runs(rng: np.random.Generator, rows: int, take: int, run: int) -> np.ndarray:
    """``take`` of ``rows`` positions, in order: runs of ``run`` neighbours, one in each of
    equal stretches of the rows (all of them over a stretch of the rows when ``take`` is more
    than half), so rows that sit together stay together."""
    if 2 * take > rows:
        return np.sort(rng.choice(rows, take, replace=False))
    runs = -(-take // run)
    edges = np.arange(runs + 1)
    stretch = edges * rows // runs  # the stretch of each run
    done = edges * take // runs  # the rows taken before each run
    length = np.diff(done)
    start = stretch[:-1] + rng.integers(0, np.diff(stretch) - length + 1)
    return np.repeat(start - done[:-1], length) + np.arange(take)


def read_dataset_runs(
    storage: Storage,
    dataset: Dataset,
    max_rows: int = 200_000,
    columns: list[str] | None = None,
    *,
    seed: int = 0,
    run: int = 100,
) -> pd.DataFrame:
    """About ``max_rows`` rows of the whole dataset (all of them if it is smaller), in file
    order, drawn with ``seed`` as runs of ``run`` neighbouring rows spread over the whole file.
    A file sorted by time or by group shows all of its periods, not just its first, and rows
    that sit together (the rows of one id) are still together. The file is read in batches of
    ``_ROW_GROUP_ROWS`` rows, each keeping its share of the sample, so memory is bounded by one
    batch and the sample whatever the row groups hold, but the requested ``columns`` of the whole
    file are read."""
    rng = np.random.default_rng(seed)
    with storage.open_read(dataset.key) as f:
        parquet = pq.ParquetFile(f)
        meta = parquet.metadata
        if meta.num_rows <= max_rows:
            return parquet.read(columns=columns).to_pandas()
        parts, seen, kept = [], 0, 0
        for batch in parquet.iter_batches(_ROW_GROUP_ROWS, columns=columns, use_threads=False):
            rows = batch.num_rows
            seen += rows
            take = round(max_rows * seen / meta.num_rows) - kept
            if take <= 0:
                continue
            table = pa.Table.from_batches([batch])
            if take < rows:
                table = table.take(_runs(rng, rows, take, run))
            parts.append(table)
            kept += take
    return pa.concat_tables(parts).to_pandas()


def dataset_row_count_and_empty_columns(
    storage: Storage, dataset: Dataset, columns: list[str]
) -> tuple[int, dict[str, bool | None]]:
    """(the rows of the dataset, and for each of ``columns`` whether it holds no value in any row:
    True or False, or None when the file cannot say). The answer comes from the file's metadata,
    which counts the missing values of every row group exactly, so no data is read. A column of
    type null (all empty in a CSV) is empty; a column of numbers with no minimum or maximum in a
    row group may hold NaN that is not counted as missing, so it is left to the caller (None)."""
    with storage.open_read(dataset.key) as f:
        parquet = pq.ParquetFile(f)
        meta, schema = parquet.metadata, parquet.schema_arrow
        leaves = {name: j for j, name in enumerate(meta.schema.names)}
        found: dict[str, bool | None] = {}
        for name in columns:
            if name not in schema.names:
                continue
            kind = schema.field(name).type
            if pa.types.is_null(kind):
                found[name] = True
                continue
            j = leaves.get(name)
            if j is None or meta.num_row_groups == 0:
                found[name] = None
                continue
            missing = 0
            for g in range(meta.num_row_groups):
                group = meta.row_group(g)
                stats = group.column(j).statistics
                if stats is None or not stats.has_null_count:
                    missing = -1
                    break
                if (
                    pa.types.is_floating(kind)
                    and not stats.has_min_max
                    and stats.null_count < group.num_rows
                ):
                    missing = -1  # NaN is not counted as missing: the file cannot say
                    break
                missing += stats.null_count
            found[name] = None if missing < 0 else missing == meta.num_rows
        return meta.num_rows, found


def _head(parquet: pq.ParquetFile, group: int, rows: int, columns) -> list[pa.RecordBatch]:
    """The first ``rows`` rows of the row group, decoding no more of it than that needs."""
    batches = parquet.iter_batches(rows, row_groups=[group], columns=columns, use_threads=False)
    return list(itertools.islice(batches, 1))


def read_dataset_spread(
    storage: Storage,
    dataset: Dataset,
    rows: int,
    columns: list[str] | None = None,
    *,
    seed: int = 0,
    max_groups: int = 8,
    per_group: int | None = None,
) -> pd.DataFrame:
    """``rows`` rows drawn with ``seed`` from at most ``max_groups`` evenly spaced row groups
    (all of their rows if there are fewer), in file order: a sample of the whole file, never
    just its head, that is the same every time.

    Without ``per_group``, memory is bounded by the groups, not by ``rows``: up to
    ``max_groups`` whole groups of ``columns`` are read before sampling. A CSV upload's groups
    hold 131,072 rows (so about 1M rows at most); a dataset written from frames (predictions,
    module output) has one group per frame, which can be larger. With ``per_group``, only the
    first ``per_group`` rows of each of those groups are read, whatever their size.
    """
    with storage.open_read(dataset.key) as f:
        parquet = pq.ParquetFile(f)
        count = parquet.metadata.num_row_groups
        groups = np.unique(np.round(np.linspace(0, count - 1, min(count, max_groups))))
        groups = groups.astype(int).tolist()
        if per_group is None:
            table = parquet.read_row_groups(groups, columns=columns) if count else None
        else:
            heads = [b for g in groups for b in _head(parquet, g, per_group, columns)]
            table = pa.Table.from_batches(heads) if heads else None
        if table is None:  # no rows
            table = parquet.schema_arrow.empty_table()
            return (table.select(columns) if columns is not None else table).to_pandas()
    if table.num_rows > rows:
        picked = np.random.default_rng(seed).choice(table.num_rows, rows, replace=False)
        table = table.take(np.sort(picked))
    return table.to_pandas()


def read_dataset_rows(
    storage: Storage,
    dataset: Dataset,
    offset: int,
    limit: int,
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """Rows ``offset`` to ``offset + limit`` (fewer at the end), reading only the row groups
    that hold them, so a page deep in a large file costs no more than the first one. They are
    read in batches of ``_PAGE_BATCH_ROWS``, so memory is bounded by the page, not the groups."""
    with storage.open_read(dataset.key) as f:
        parquet = pq.ParquetFile(f)
        meta = parquet.metadata
        groups, start, first_row = [], 0, None
        for index in range(meta.num_row_groups):
            rows = meta.row_group(index).num_rows
            if start + rows > offset and start < offset + limit:
                groups.append(index)
                first_row = start if first_row is None else first_row
            start += rows
        if not groups:  # past the end: no rows, the columns all the same
            table = parquet.schema_arrow.empty_table()
            return (table.select(columns) if columns is not None else table).to_pandas()
        skip, batches, wanted = offset - first_row, [], limit
        batches_of = parquet.iter_batches(
            _PAGE_BATCH_ROWS, row_groups=groups, columns=columns, use_threads=False
        )
        for batch in batches_of:
            if skip >= len(batch):
                skip -= len(batch)
                continue
            batches.append(batch.slice(skip, wanted))
            wanted -= len(batches[-1])
            skip = 0
            if wanted <= 0:
                break
    return pa.Table.from_batches(batches).to_pandas()


# How a spreadsheet tells a formula, in full width too; a plain number that starts so is none.
_FORMULA = r"^[=+\-@\t\r＝＋－＠]"
_NUMBER = r"^[+\-][0-9][0-9,]*(\.[0-9]+)?([eE][+\-]?[0-9]+)?%?$"


def _as_text(column: pa.Array) -> pa.Array:
    """``column`` with a ``'`` before each text a spreadsheet would take for a formula."""
    if pa.types.is_dictionary(column.type):
        column = column.cast(column.type.value_type)
    if not (pa.types.is_string(column.type) or pa.types.is_large_string(column.type)):
        return column
    formula = pc.and_not(
        pc.match_substring_regex(column, _FORMULA), pc.match_substring_regex(column, _NUMBER)
    )
    quote = pa.scalar("'", column.type)
    marked = pc.binary_join_element_wise(quote, column, pa.scalar("", column.type))
    return pc.if_else(formula, marked, column)


def export_csv(storage: Storage, dataset: Dataset, *, spreadsheet: bool = False) -> Iterator[bytes]:
    """The dataset as UTF-8 CSV with a header, yielded in batches of rows. For a
    ``spreadsheet``, texts and column names it would run as formulas are written as text."""
    with storage.open_read(dataset.key) as f:
        batches = pq.ParquetFile(f).iter_batches(batch_size=_EXPORT_BATCH_ROWS)
        for number, batch in enumerate(batches):
            if spreadsheet:
                names = _as_text(pa.array(batch.schema.names, pa.string())).to_pylist()
                batch = pa.RecordBatch.from_arrays(
                    [_as_text(column) for column in batch.columns], names=names
                )
            out = io.BytesIO()
            pacsv.write_csv(batch, out, pacsv.WriteOptions(include_header=number == 0))
            yield out.getvalue()
