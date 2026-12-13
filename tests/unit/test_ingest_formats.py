import datetime
import decimal
import gzip
import io
import uuid
import zipfile

import openpyxl
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fione import db
from fione.auth import service as auth
from fione.auth.roles import Role
from fione.projects import ingest, service
from fione.projects.ingest import IngestError
from fione.projects.service import DatasetType
from fione.storage import LocalStorage

CSV = (
    "n,x,s,d,t,b\n"
    "1,1.5,alice,2024-01-02,2024-01-02 03:04:05,true\n"
    "2,2,bob,2024-02-03,2024-02-03 00:00:00,false\n"
    ",,,,,\n"
    "3,,carol,,,true\n"
)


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
def project(conn):
    owner = auth.create_user(conn, "owner", "pw-owner-1", Role.EDITOR)
    return service.create_project(conn, owner, "demo")


def load(conn, storage, project, data: bytes, **kw):
    ds = ingest.ingest_csv(
        storage, conn, project.id, "data", DatasetType.TRAIN, io.BytesIO(data), **kw
    )
    return ds, ingest.read_dataset(storage, ds, nullable_dtypes=True)


def parquet_bytes(table: pa.Table) -> bytes:
    out = io.BytesIO()
    pq.write_table(table, out)
    return out.getvalue()


def xlsx_bytes(*rows, extra_sheet=False) -> bytes:
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(list(row))
    if extra_sheet:
        book.create_sheet("other").append(["not", "read"])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def rezip(data: bytes, name: str, edit) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            content = source.read(info)
            target.writestr(info.filename, edit(content) if info.filename == name else content)
    return out.getvalue()


# Parquet


def test_parquet_types_become_the_types_an_upload_has(conn, storage, project):
    table = pa.table(
        {
            "small": pa.array([1, None], pa.int8()),
            "float": pa.array([1.5, None], pa.float32()),
            "money": pa.array([decimal.Decimal("1.25"), None], pa.decimal128(10, 2)),
            "text": pa.array(["a", ""], pa.large_string()),
            "level": pa.array(["x", "y"]).dictionary_encode(),
            "raw": pa.array([b"ok", None], pa.binary()),
            "day": pa.array([datetime.date(2024, 1, 2), None], pa.date64()),
            "empty": pa.nulls(2),
            "items": pa.array([[1, 2], None], pa.list_(pa.int64())),
            "id": pa.ExtensionArray.from_storage(
                pa.uuid(), pa.array([uuid.UUID(int=1).bytes, None], pa.binary(16))
            ),
        }
    )
    ds, df = load(conn, storage, project, parquet_bytes(table))
    assert dict(ds.schema) == {
        "small": "int64",
        "float": "double",
        "money": "double",
        "text": "string",
        "level": "string",
        "raw": "string",
        "day": "date32[day]",
        "empty": "string",
        "items": "string",
        "id": "string",
    }
    assert df["items"][0] == "[1,2]" and df["id"][0] == str(uuid.UUID(int=1))
    assert df["text"].isna().tolist() == [False, True]


def test_parquet_from_pandas_drops_the_unnamed_index_only(conn, storage, project):
    out = io.BytesIO()
    pd.DataFrame({"a": [1, 2]}, index=[5, 9]).to_parquet(out)
    ds, _ = load(conn, storage, project, out.getvalue())
    assert ds.schema == [("a", "int64")]
    out = io.BytesIO()
    pd.DataFrame({"a": [1, 2]}, index=pd.Index([5, 9], name="key")).to_parquet(out)
    ds, _ = load(conn, storage, project, out.getvalue())
    assert [name for name, _ in ds.schema] == ["a", "key"]


def test_parquet_duplicate_names_are_made_unique(conn, storage, project):
    table = pa.Table.from_arrays([pa.array([1]), pa.array([2])], names=["a", "a"])
    ds, _ = load(conn, storage, project, parquet_bytes(table))
    assert [name for name, _ in ds.schema] == ["a", "a_2"]


def test_parquet_over_the_limit_once_decoded(conn, storage, project):
    data = parquet_bytes(pa.table({"s": ["x" * 1000] * 5000}))
    assert len(data) < 100_000
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(conn, storage, project, data, max_bytes=100_000)


def test_parquet_damaged_and_empty(conn, storage, project):
    data = parquet_bytes(pa.table({"a": [1, 2, 3]}))
    with pytest.raises(IngestError, match="could not read the Parquet file"):
        load(conn, storage, project, data[:4] + b"\0" * 20 + data[-8:])
    with pytest.raises(IngestError, match="no data rows"):
        load(conn, storage, project, parquet_bytes(pa.table({"a": pa.array([], pa.int64())})))


def test_csv_starting_with_the_parquet_magic_stays_csv(conn, storage, project):
    ds, _ = load(conn, storage, project, b"PAR1,b\n1,2\n")
    assert ds.schema == [("PAR1", "int64"), ("b", "int64")]


def test_parquet_compressed_with_gzip(conn, storage, project):
    data = gzip.compress(parquet_bytes(pa.table({"a": [1, 2]})))
    ds, _ = load(conn, storage, project, data)
    assert ds.n_rows == 2


# Excel


def test_workbook_reads_like_the_csv_of_the_same_table(conn, storage, project):
    day, stamp = datetime.date, datetime.datetime
    book = xlsx_bytes(
        ["n", "x", "s", "d", "t", "b"],
        [1, 1.5, "alice", day(2024, 1, 2), stamp(2024, 1, 2, 3, 4, 5), True],
        [2, 2, "bob", day(2024, 2, 3), stamp(2024, 2, 3), False],
        [],
        [3, None, "carol", None, None, True],
        extra_sheet=True,
    )
    ds, df = load(conn, storage, project, book)
    csv_ds, csv_df = load(conn, storage, project, CSV.replace(",,,,,\n", "").encode())
    assert ds.schema == csv_ds.schema
    pd.testing.assert_frame_equal(df, csv_df)


def test_workbook_text_with_line_breaks_commas_and_leading_blank_rows(conn, storage, project):
    book = xlsx_bytes([], ["a", "b"], ['one,\n"two"', "12,500"], ["three", "7"])
    ds, df = load(conn, storage, project, book)
    assert ds.schema == [("a", "string"), ("b", "int64")]
    assert df["a"][0] == 'one,\n"two"' and df["b"].tolist() == [12500, 7]


def test_workbook_error_cells_are_missing(conn, storage, project):
    book = xlsx_bytes(["a", "b"], [1, "#DIV/0!"], [2, 3])
    ds, _ = load(conn, storage, project, book)
    assert ds.schema == [("a", "int64"), ("b", "int64")]


@pytest.mark.parametrize("dimension", [b'<dimension ref="A1"/>', b""])
def test_workbook_with_a_wrong_or_missing_dimension_is_read_whole(
    conn, storage, project, dimension
):
    book = xlsx_bytes(["a", "b"], [1, 2], [3, 4])
    broken = rezip(
        book,
        "xl/worksheets/sheet1.xml",
        lambda xml: xml.replace(b'<dimension ref="A1:B3"/>', dimension),
    )
    assert broken != book
    ds, _ = load(conn, storage, project, broken)
    assert (ds.n_rows, ds.n_cols) == (2, 2)


def test_workbook_value_past_the_header_is_refused(conn, storage, project):
    with pytest.raises(IngestError, match="row 3 has a value past the last column name"):
        load(conn, storage, project, xlsx_bytes(["a", None], [1], [2, "note"]))


def test_workbook_without_rows(conn, storage, project):
    for book in (xlsx_bytes(), xlsx_bytes(["a", "b"])):
        with pytest.raises(IngestError, match="no data rows"):
            load(conn, storage, project, book)


def test_workbook_over_the_limit(conn, storage, project):
    book = xlsx_bytes(["s"], *[["x" * 1000]] * 2000)
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(conn, storage, project, book, max_bytes=200_000)


def test_the_workbook_limit_counts_bytes_not_characters(conn, storage, project):
    # about 2.4 MB of CSV in 0.8 million characters
    book = xlsx_bytes(["s"], *[["\u3042" * 1000]] * 800)
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(conn, storage, project, book, max_bytes=1_200_000)


def test_other_binary_files_are_refused(conn, storage, project):
    with pytest.raises(IngestError, match="save it as .xlsx"):
        load(conn, storage, project, bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 100)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("a.csv", "a\n1\n")
    with pytest.raises(IngestError, match="holds no document"):
        load(conn, storage, project, out.getvalue())
    with pytest.raises(IngestError, match="not an Excel workbook"):  # a Word file on its own
        types = rezip(out.getvalue(), "a.csv", lambda data: data)
        with zipfile.ZipFile(word := io.BytesIO(types), "a") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
        load(conn, storage, project, word.getvalue())
    with pytest.raises(IngestError, match="could not read the zip file"):
        load(conn, storage, project, out.getvalue()[:40])
    with pytest.raises(IngestError, match="could not read the Excel file"):
        load(
            conn, storage, project, rezip(xlsx_bytes(["a"], [1]), "xl/workbook.xml", lambda _: b"<")
        )


# Files made to cost far more than they are


def dictionary_of(value: str, rows: int) -> pa.Array:
    return pa.DictionaryArray.from_arrays(pa.array([0] * rows, pa.int32()), pa.array([value]))


def peak_of(call) -> int:
    """The bytes Arrow holds at most while ``call`` runs, over what it holds before it."""
    pool = pa.proxy_memory_pool(pa.default_memory_pool())
    before = pa.default_memory_pool()
    pa.set_memory_pool(pool)
    try:
        call()
    finally:
        pa.set_memory_pool(before)
    return pool.max_memory()


@pytest.mark.parametrize("name", ["s", "__index_level_0__"])
def test_parquet_dictionary_of_long_texts_is_not_decoded_past_the_limit(
    conn, storage, project, name
):
    value = "x" * 2_000_000
    table = pa.table({name: dictionary_of(value, 1024), "n": range(1024)})
    data = parquet_bytes(table)

    def upload():
        if name == "s":
            with pytest.raises(ValueError, match="too large once unpacked"):
                load(conn, storage, project, data, max_bytes=10_000_000)
        else:  # the index is not a column of the dataset, so it is never decoded
            ds = ingest.ingest_csv(
                storage,
                conn,
                project.id,
                "d",
                DatasetType.TRAIN,
                io.BytesIO(data),
                max_bytes=10_000_000,
            )
            assert ds.schema == [("n", "int64")]

    assert peak_of(upload) < 100_000_000


def test_parquet_lists_over_the_limit_are_refused_before_they_are_read(conn, storage, project):
    offsets = pa.array(range(0, 1024 * 20_000 + 1, 20_000), pa.int32())
    lists = pa.ListArray.from_arrays(offsets, pa.repeat(pa.scalar(0, pa.int8()), 1024 * 20_000))
    data = parquet_bytes(pa.table({"items": lists}))

    def upload():
        with pytest.raises(ValueError, match="too large once unpacked"):
            load(conn, storage, project, data, max_bytes=10_000_000)

    assert peak_of(upload) < 10_000_000


def test_parquet_lists_and_structs_of_repeated_texts(conn, storage, project):
    table = pa.table(
        {
            "items": pa.array([["a", "a"], None], pa.list_(pa.string())),
            "pair": pa.array([{"k": "a"}, {"k": "b"}]),
        }
    )
    _, df = load(conn, storage, project, parquet_bytes(table))
    assert df["items"][0] == '["a","a"]' and df["pair"][1] == '{"k":"b"}'


@pytest.mark.parametrize(
    "column",
    [
        pa.array([-1_000_000], pa.date32()),
        pa.array([10**15], pa.timestamp("s")),
    ],
)
def test_parquet_dates_no_date_holds_are_refused(conn, storage, project, column):
    with pytest.raises(IngestError, match="outside the years 1 to 9999"):
        load(conn, storage, project, parquet_bytes(pa.table({"d": column})))


def test_parquet_value_that_cannot_be_read_is_refused(conn, storage, project):
    lists = pa.array([[10**15]], pa.list_(pa.timestamp("s")))
    with pytest.raises(IngestError, match="could not read the Parquet file"):
        load(conn, storage, project, parquet_bytes(pa.table({"d": lists})))


def test_workbook_with_oversized_styles_is_refused(conn, storage, project):
    book = rezip(
        xlsx_bytes(["a"], [1]),
        "xl/styles.xml",
        lambda xml: xml.replace(b"</styleSheet>", b" " * (5 * 2**20) + b"</styleSheet>"),
    )
    with pytest.raises(IngestError, match="styles or other parts are too large"):
        load(conn, storage, project, book)


@pytest.mark.parametrize(
    "above", [[["Sales report"]], [["Sales report"], [], ["as of May"]], [["Sales report"], []]]
)
def test_workbook_title_rows_above_the_header_are_skipped(conn, storage, project, above):
    ds, _ = load(conn, storage, project, xlsx_bytes(*above, ["a", "b"], [1, 2]))
    assert ds.schema == [("a", "int64"), ("b", "int64")] and ds.n_rows == 1


def test_workbook_row_of_one_cell_stays_the_header_of_a_table_of_one_column(conn, storage, project):
    ds, _ = load(conn, storage, project, xlsx_bytes(["name"], ["x"], ["y"]))
    assert ds.schema == [("name", "string")] and ds.n_rows == 2


def test_workbook_header_with_an_unnamed_first_column_is_kept(conn, storage, project):
    ds, _ = load(conn, storage, project, xlsx_bytes([None, "a"], ["r1", "x"]))
    assert ds.schema == [("column_1", "string"), ("a", "string")] and ds.n_rows == 1


def test_workbook_numbers_under_a_lone_name_are_not_taken_for_the_header(conn, storage, project):
    with pytest.raises(IngestError, match="past the last column name"):
        load(conn, storage, project, xlsx_bytes(["name"], [1, 2]))


@pytest.mark.parametrize("encoding", ["DELTA_BYTE_ARRAY", "DELTA_LENGTH_BYTE_ARRAY"])
def test_parquet_texts_in_delta_encodings(conn, storage, project, encoding):
    out = io.BytesIO()
    table = pa.table({"s": [f"row {i}" for i in range(200)]})
    pq.write_table(table, out, use_dictionary=False, column_encoding={"s": encoding})
    ds, df = load(conn, storage, project, out.getvalue())
    assert ds.n_rows == 200 and df["s"][199] == "row 199"


def test_parquet_index_read_as_plain_text_counts_against_the_limit(conn, storage, project):
    out = io.BytesIO()
    table = pa.table({"__index_level_0__": ["x" * 100_000] * 2000, "n": range(2000)})
    pq.write_table(
        table,
        out,
        use_dictionary=False,
        column_encoding={"__index_level_0__": "DELTA_BYTE_ARRAY", "n": "PLAIN"},
    )
    assert len(out.getvalue()) < 1_000_000
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(conn, storage, project, out.getvalue(), max_bytes=10_000_000)


def test_parquet_maps_with_text_keys(conn, storage, project):
    maps = pa.array([[("a", 1), ("b", 2)], None, []], pa.map_(pa.string(), pa.int64()))
    nested = pa.array([[[("k", "v")]], None, []], pa.list_(pa.map_(pa.string(), pa.string())))
    _, df = load(conn, storage, project, parquet_bytes(pa.table({"m": maps, "l": nested})))
    assert df["m"][0] == '[["a",1],["b",2]]' and df["l"][0] == '[[["k","v"]]]'


@pytest.mark.parametrize(
    "rows",
    [
        # a column of data with a note beside a later value
        [["comment"], ["good"], ["bad"], ["fine"], ["great", "see note"], ["ok", "x"]],
        [["comment"], ["good"], ["great", "see note"], ["ok"]],
        [["name"], ["a"], ["b"], ["c", "d"], ["e", "f"]],
        # more than one title row with nothing to set them apart, or too many of them
        [["Sales"], ["as of May"], ["a", "b"], [1, 2]],
        [["1"], [], ["2"], ["3"], ["4"], ["a", "b"], [1, 2]],
    ],
)
def test_workbook_rows_that_may_be_data_are_never_dropped_as_a_title(conn, storage, project, rows):
    with pytest.raises(IngestError, match="past the last column name"):
        load(conn, storage, project, xlsx_bytes(*rows))


def test_workbook_title_above_a_header_and_a_row_of_one_value(conn, storage, project):
    book = xlsx_bytes(["Sales 2026"], ["id", "name"], [1], [2, "b"])
    ds, _ = load(conn, storage, project, book)
    assert ds.schema == [("id", "int64"), ("name", "string")] and ds.n_rows == 2


def test_parquet_dropped_index_of_many_texts_is_counted_once(conn, storage, project):
    table = pa.table(
        {"__index_level_0__": [f"id-{i:012d}" for i in range(100_000)], "n": range(100_000)}
    )
    _, df = load(conn, storage, project, parquet_bytes(table), max_bytes=12_000_000)
    assert len(df) == 100_000 and list(df.columns) == ["n"]


@pytest.mark.parametrize(
    "column, encoding",
    [
        (pa.array([["x" * 10_000] * 5000]), {"a.list.element": "DELTA_BYTE_ARRAY"}),
        (pa.array([[None] * 5000], pa.list_(pa.struct([("n" * 10_000, pa.int8())]))), None),
    ],
)
def test_parquet_nested_column_is_bounded_before_it_is_read(
    conn, storage, project, monkeypatch, column, encoding
):
    out = io.BytesIO()
    options = {"use_dictionary": False, "column_encoding": encoding} if encoding else {}
    pq.write_table(pa.table({"a": column}), out, **options)
    assert len(out.getvalue()) < 100_000
    monkeypatch.setattr(ingest, "_write_plain", lambda *args: pytest.fail("the file was read"))
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(conn, storage, project, out.getvalue(), max_bytes=10_000_000)


def test_parquet_long_delta_texts_are_read_a_few_rows_at_a_time(tmp_path):
    path = tmp_path / "delta.parquet"
    pq.write_table(
        pa.table({"t": ["x" * 1_000_000] * 200}),
        path,
        use_dictionary=False,
        column_encoding={"t": "DELTA_BYTE_ARRAY"},
    )
    with pq.ParquetFile(path) as source:
        batch_rows, _ = ingest._check_parquet_size(source, 10_000_000)
    assert 1 <= batch_rows <= 10


def test_parquet_nested_texts_over_several_row_groups(conn, storage, project):
    n = 30_000
    table = pa.table(
        {
            "l": pa.array([["a", "b"]] * n),
            "s": pa.array([{"k": "v"}] * n),
            "m": pa.array([[("k", "v")]] * n, pa.map_(pa.string(), pa.string())),
        }
    )
    out = io.BytesIO()
    pq.write_table(table, out, row_group_size=10_000)
    _, df = load(conn, storage, project, out.getvalue())
    assert len(df) == n and df["l"].iloc[-1] == '["a","b"]'


def test_parquet_many_delta_columns_share_the_rows_read_at_once(tmp_path):
    path = tmp_path / "delta.parquet"
    names = [f"c{i}" for i in range(20)]
    pq.write_table(
        pa.table({name: ["x" * 100_000] * 100 for name in names}),
        path,
        use_dictionary=False,
        column_encoding={name: "DELTA_BYTE_ARRAY" for name in names},
    )
    with pq.ParquetFile(path) as source:
        batch_rows, _ = ingest._check_parquet_size(source, 10_000_000)
    assert batch_rows * len(names) * 100_000 <= 10_000_000


def test_parquet_field_names_count_as_json_writes_them(conn, storage, project, monkeypatch):
    lists = pa.array([[None] * 1000], pa.list_(pa.struct([("\x01" * 2000, pa.int8())])))
    data = parquet_bytes(pa.table({"a": lists}))
    monkeypatch.setattr(ingest, "_write_plain", lambda *args: pytest.fail("the file was read"))
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(conn, storage, project, data, max_bytes=10_000_000)  # 2 MB of names, 12 MB of text


def test_parquet_dotted_names_and_lists_of_numbers_are_not_charged_for_names(
    conn, storage, project
):
    name = "sensor." + "temperature_celsius_of_the_reading" * 3
    table = pa.table({name: range(20_000), "tokens": [[1, 2, 3, 4]] * 20_000})
    _, df = load(conn, storage, project, parquet_bytes(table), max_bytes=1_500_000)
    assert len(df) == 20_000 and df["tokens"][0] == "[1,2,3,4]"


@pytest.mark.parametrize(
    "column",
    [
        pa.array([[{"n": None}] * 200_000], pa.list_(pa.struct([("n", pa.int8())]))),
        pa.array([{"l": [None] * 200_000}], pa.struct([("l", pa.list_(pa.int8()))])),
        pa.array([[[None] * 1000] * 200], pa.list_(pa.list_(pa.int8()))),
    ],
)
def test_parquet_cell_of_too_many_values_is_refused(conn, storage, project, column):
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(conn, storage, project, parquet_bytes(pa.table({"a": column})), max_bytes=10_000_000)


def test_parquet_values_of_each_row_are_counted_in_slices_too():
    lists = pa.array([[1], [1, 2], None, [1, 2, 3]], pa.list_(pa.int8()))
    fixed = pa.array([[1, 2], [3, 4], [5, 6]], pa.list_(pa.int8(), 2))
    assert ingest._row_values(lists[1:]).tolist() == [3, 1, 4]
    assert ingest._row_values(fixed[1:]).tolist() == [3, 3]


def test_parquet_rows_read_a_few_at_a_time_are_joined(conn, storage, project, monkeypatch):
    out = io.BytesIO()
    n = 3000
    table = pa.table(
        {"long": ["x" * 2000] * n, "word": [f"w{i // 700}" for i in range(n)], "n": range(n)}
    )
    pq.write_table(
        table,
        out,
        use_dictionary=["word"],
        column_encoding={"long": "DELTA_BYTE_ARRAY", "n": "PLAIN"},
        row_group_size=1000,
    )
    sizes = []
    plain_column = ingest._plain_column
    monkeypatch.setattr(
        ingest,
        "_plain_column",
        lambda column, name: sizes.append(len(column)) or plain_column(column, name),
    )
    monkeypatch.setattr(ingest, "_DELTA_BATCH_ROWS", 10_000)  # as if the limit cut the rows
    _, df = load(conn, storage, project, out.getvalue())
    assert max(sizes) > 1000
    assert df["word"].tolist() == [f"w{i // 700}" for i in range(n)] and df["n"].sum() == sum(
        range(n)
    )
