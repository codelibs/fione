import gzip
import io
import zipfile

import openpyxl
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from fione import db
from fione.auth import service as auth
from fione.auth.roles import Role
from fione.projects import documents, ingest, service
from fione.projects.ingest import IngestError
from fione.projects.service import DatasetType
from fione.storage import LocalStorage

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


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


@pytest.fixture
def load(conn, storage, project):
    """(the rows as tuples, what was not read) of an upload."""

    def run(data: bytes, **kw):
        ds = ingest.ingest_csv(
            storage, conn, project.id, "docs", DatasetType.TRAIN, io.BytesIO(data), **kw
        )
        assert [name for name, _ in ds.schema] == ["path", "folder", "text"]
        frame = ingest.read_dataset(storage, ds).astype(object)
        rows = [tuple(r) for r in frame.where(frame.notna(), None).itertuples(index=False)]
        return rows, ingest.skipped_documents(storage, ds)

    return run


def zip_bytes(files: dict, compression=zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return out.getvalue()


def docx_bytes(body: str, head: str = "") -> bytes:
    xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>{head}'
        f'<w:document xmlns:w="{W}" xmlns:mc="urn:mc"><w:body>{body}</w:body></w:document>'
    )
    return zip_bytes({"[Content_Types].xml": "<Types/>", "word/document.xml": xml})


def paragraph(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def pdf_bytes(
    *pages: str, password: str | None = None, owner: str | None = None, algorithm="RC4-128"
) -> bytes:
    """A PDF with one line of text a page; a page of "" has none, as a scan."""
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    for text in pages:
        page = writer.add_blank_page(200, 200)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        if text:
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(stream)
    if password is not None:
        writer.encrypt(password, owner, algorithm=algorithm)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def patch_entry(data: bytes, offset_local: int, offset_central: int, value: bytes) -> bytes:
    """Overwrite a field of the only entry's local and central headers."""
    out = bytearray(data)
    for signature, offset in ((b"PK\x03\x04", offset_local), (b"PK\x01\x02", offset_central)):
        at = out.find(signature) + offset
        out[at : at + len(value)] = value
    return bytes(out)


def test_one_row_per_document(load):
    word = docx_bytes(
        "<w:p><w:pPr><w:tabs><w:tab/></w:tabs></w:pPr><w:r><w:t>Minutes</w:t><w:tab/>"
        "<w:t>of May</w:t><w:br/><w:t>draft</w:t></w:r></w:p>"
        "<mc:AlternateContent><mc:Choice>" + paragraph("boxed") + "</mc:Choice>"
        "<mc:Fallback>" + paragraph("boxed") + "</mc:Fallback></mc:AlternateContent>"
        "<w:p><w:del><w:r><w:delText>gone</w:delText></w:r></w:del></w:p>"
    )
    rows, skipped = load(
        zip_bytes(
            {
                "readme.md": "# Title\r\nbody\r\n",
                "reports/": "",
                "reports/a.pdf": pdf_bytes("first page", "second page"),
                "reports/2024/notes.TXT": "plain",
                "minutes/b.docx": word,
            }
        )
    )
    assert rows == [
        ("readme.md", None, "# Title\nbody"),
        ("reports/2024/notes.TXT", "reports", "plain"),
        ("minutes/b.docx", "minutes", "Minutes\tof May\ndraft\nboxed"),
        ("reports/a.pdf", "reports", "first page\nsecond page"),
    ]
    assert skipped == {}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp932", "euc_jp"])
def test_japanese_encodings(load, encoding):
    text = "これは日本語の文書です。表とソースを含みます。"
    rows, _ = load(zip_bytes({"議事録/一.txt": text.encode(encoding), "a.txt": "a"}))
    assert rows == [("議事録/一.txt", "議事録", text), ("a.txt", None, "a")]


@pytest.mark.parametrize("encoding", ["cp932", "utf-8"])
def test_names_not_marked_as_utf8(load, encoding):
    # written by Japanese Windows (cp932) and macOS (UTF-8): no flag, so zipfile reads cp437
    name = "表示/予定.txt".encode(encoding)
    placeholder = b"x" * len(name)
    data = zip_bytes({placeholder.decode(): "text", "a.txt": "a"}).replace(placeholder, name)
    rows, _ = load(data)
    assert rows == [("表示/予定.txt", "表示", "text"), ("a.txt", None, "a")]


def test_what_is_not_read_is_counted_by_reason(load):
    rows, skipped = load(
        zip_bytes(
            {
                "good.txt": "kept",
                "photo.png": b"\x89PNG",
                "inner.zip": zip_bytes({"a.txt": "nested"}),
                "data.csv": "a\n1\n",
                "scan.pdf": pdf_bytes("", ""),
                "blank.txt": " \n ",
                "locked.pdf": pdf_bytes("secret", password="pw"),
                "broken.pdf": b"%PDF-1.7 nothing",
                "broken.docx": b"not a zip",
                "binary.txt": b"\x00\x01\x02\xff",
                "utf16.txt": "text".encode("utf-16"),
            }
        )
    )
    assert rows == [("good.txt", None, "kept")]
    assert skipped == {"unsupported": 3, "no_text": 2, "encrypted": 1, "unreadable": 4}


def test_a_pdf_that_only_restricts_permissions_is_read(load):
    rows, skipped = load(zip_bytes({"a.pdf": pdf_bytes("open", password="", owner="o")}))
    assert rows == [("a.pdf", None, "open")] and skipped == {}


@pytest.mark.parametrize("algorithm", ["AES-128", "AES-256"])
def test_an_aes_encrypted_pdf_is_read_when_it_opens_without_a_password(load, algorithm):
    restricted = pdf_bytes("open", password="", owner="o", algorithm=algorithm)
    locked = pdf_bytes("secret", password="pw", algorithm=algorithm)
    rows, skipped = load(zip_bytes({"a.pdf": restricted, "b.pdf": locked}))
    assert rows == [("a.pdf", None, "open")] and skipped == {"encrypted": 1}


def test_system_files_are_ignored(load):
    rows, skipped = load(
        zip_bytes(
            {
                "a/x.txt": "x",
                "__MACOSX/a/._x.txt": b"\x00",
                "a/.DS_Store": b"\x00",
                "a/~$draft.docx": b"\x00",
                "Thumbs.db": b"\x00",
                "y.txt": "y",
            }
        )
    )
    assert rows == [("a/x.txt", "a", "x"), ("y.txt", None, "y")] and skipped == {}


def test_windows_separators_and_parent_references(load):
    rows, _ = load(zip_bytes({"a\\b.txt": "one", "../../c.txt": "two", "/d/e.txt": "three"}))
    assert [r[:2] for r in rows] == [("a/b.txt", "a"), ("c.txt", None), ("d/e.txt", "d")]


def test_a_folder_that_holds_every_file_is_not_part_of_the_paths(load):
    files = {"batch/paid/a.txt": "x", "batch/unpaid/b.txt": "y", "batch/c.txt": "z"}
    rows, _ = load(zip_bytes({**files, "__MACOSX/batch/._c.txt": "junk"}))
    assert [r[:2] for r in rows] == [
        ("paid/a.txt", "paid"),
        ("unpaid/b.txt", "unpaid"),
        ("c.txt", None),
    ]


def test_a_gzipped_zip(load):
    rows, _ = load(gzip.compress(zip_bytes({"a.txt": "x"})))
    assert rows == [("a.txt", None, "x")]


def test_a_workbook_is_still_read_as_excel(conn, storage, project):
    book = openpyxl.Workbook()
    book.active.append(["a"])
    book.active.append([1])
    out = io.BytesIO()
    book.save(out)
    ds = ingest.ingest_csv(
        storage, conn, project.id, "x", DatasetType.TRAIN, io.BytesIO(out.getvalue())
    )
    assert [name for name, _ in ds.schema] == ["a"]


def test_an_archive_with_nothing_to_read_is_refused(load):
    message = r"holds no document that can be read \(not read: 2 unsupported type, 1 without text\)"
    with pytest.raises(IngestError, match=message):
        load(zip_bytes({"a.png": b"x", "b.jpg": b"x", "c.pdf": pdf_bytes("")}))
    with pytest.raises(IngestError, match="holds no document that can be read$"):
        load(zip_bytes({"folder/": ""}))


def test_an_encrypted_entry_is_not_opened(load):
    data = zip_bytes({"a.txt": "x"}, zipfile.ZIP_STORED)
    with pytest.raises(IngestError, match="1 encrypted"):
        load(patch_entry(data, 6, 8, b"\x01\x00"))


def test_compressions_without_a_bound_are_not_unpacked(load):
    with pytest.raises(IngestError, match="1 unreadable"):
        load(zip_bytes({"a.txt": "x" * 1000}, zipfile.ZIP_BZIP2))


def test_a_size_understated_in_the_header_is_not_believed(load):
    data = zip_bytes({"a.txt": "x" * 100_000})
    with pytest.raises(IngestError, match="1 unreadable"):
        load(patch_entry(data, 22, 24, (10).to_bytes(4, "little")))


def test_a_file_over_the_size_of_one_document(load, monkeypatch):
    monkeypatch.setattr(documents, "MAX_TEXT_BYTES", 1000)
    rows, skipped = load(zip_bytes({"a.txt": "x" * 1001, "b.txt": "y"}))
    assert rows == [("b.txt", None, "y")] and skipped == {"too_large": 1}


def test_what_the_archive_holds_is_bounded_by_the_upload_limit(load):
    bomb = zip_bytes({f"{i}.txt": "x" * 100_000 for i in range(20)})
    assert len(bomb) < 10_000
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(bomb, max_bytes=1_000_000)


def listed_many_times(data: bytes, times: int) -> bytes:
    """A ZIP of one entry whose line of the list of entries is repeated."""
    start, end = data.index(b"PK\x01\x02"), data.index(b"PK\x05\x06")
    listing = data[start:end] * times
    tail = bytearray(data[end:])
    tail[8:12] = times.to_bytes(2, "little") * 2
    tail[12:16] = len(listing).to_bytes(4, "little")
    return data[:start] + listing + bytes(tail)


def test_an_entry_listed_many_times_is_counted_each_time(load):
    data = zip_bytes({"a.txt": "x" * 100_000})
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(listed_many_times(data, 20), max_bytes=1_000_000)
    damaged = patch_entry(data, 16, 14, b"\0\0\0\0")  # the CRC: it fails once unpacked
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(listed_many_times(damaged, 20), max_bytes=1_000_000)


def test_the_body_of_a_word_document_counts_as_unpacked(load):
    empty = docx_bytes("<w:p/>" * 20_000)
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(zip_bytes({f"{i}.docx": empty for i in range(10)}), max_bytes=500_000)


def test_the_text_of_one_document_is_bounded(load, monkeypatch):
    monkeypatch.setattr(documents, "MAX_TEXT_BYTES", 1000)
    rows, skipped = load(
        zip_bytes(
            {
                "a.docx": docx_bytes(paragraph("x" * 1001)),
                "b.pdf": pdf_bytes("y" * 1001),
                "c.txt": "kept",
            }
        )
    )
    assert rows == [("c.txt", None, "kept")] and skipped == {"too_large": 2}


def test_only_so_many_archives_are_read_at_once(load):
    for _ in range(documents.MAX_AT_ONCE):
        assert documents._reading.acquire(blocking=False)
    try:
        with pytest.raises(IngestError, match="try again shortly"):
            load(zip_bytes({"a.txt": "x"}))
    finally:
        for _ in range(documents.MAX_AT_ONCE):
            documents._reading.release()
    assert load(zip_bytes({"a.txt": "x"}))[0] == [("a.txt", None, "x")]


def test_the_text_of_the_documents_is_bounded_by_the_upload_limit(load):
    # a few KB of PDF hold little as files and much as text once a page is repeated
    writer = PdfWriter()
    writer.append(io.BytesIO(pdf_bytes("y" * 2000)))
    for _ in range(199):
        writer.add_page(writer.pages[0])
    out = io.BytesIO()
    writer.write(out)
    assert len(out.getvalue()) < 100_000
    with pytest.raises(ValueError, match="too large once unpacked"):
        load(zip_bytes({"a.pdf": out.getvalue()}), max_bytes=100_000)


def test_the_number_of_files_is_bounded(load, monkeypatch):
    monkeypatch.setattr(documents, "MAX_ENTRIES", 3)
    with pytest.raises(IngestError, match="holds more than 3 files"):
        load(zip_bytes({f"{i}.txt": "x" for i in range(4)}))


def test_a_list_of_entries_too_large_to_read(load, monkeypatch):
    monkeypatch.setattr(documents, "MAX_DIRECTORY_BYTES", 100)
    with pytest.raises(IngestError, match="holds more than"):
        load(zip_bytes({f"{i}.txt": "x" for i in range(4)}))


def test_pages_of_a_pdf_are_bounded(load, monkeypatch):
    monkeypatch.setattr(documents, "MAX_PDF_PAGES", 2)
    rows, skipped = load(
        zip_bytes({"long.pdf": pdf_bytes("a", "b", "c"), "short.pdf": pdf_bytes("a", "b")})
    )
    assert rows == [("short.pdf", None, "a\nb")] and skipped == {"too_large": 1}


def test_a_pdf_that_takes_too_long_is_skipped(load, monkeypatch):
    monkeypatch.setattr(documents, "PDF_SECS", 0.0001)
    rows, skipped = load(zip_bytes({"a.pdf": pdf_bytes("x"), "b.txt": "kept"}))
    assert rows == [("b.txt", None, "kept")] and skipped == {"timeout": 1}


def test_a_pdf_that_ends_the_process_is_skipped_and_the_rest_are_read(load, monkeypatch, tmp_path):
    script = tmp_path / "fake.py"
    script.write_text(
        "import os, sys\n"
        "print('ready', flush=True)\n"
        "for i in range(int(sys.argv[2]), int(sys.argv[3])):\n"
        "    if i == 1:\n"
        "        os._exit(9)\n"
        '    print(\'{"status": "ok", "text": "%d"}\' % i, flush=True)\n'
    )
    monkeypatch.setattr(documents, "_PDF_SCRIPT", script)
    rows, skipped = load(zip_bytes({f"{i}.pdf": b"x" for i in range(4)}))
    assert [r[2] for r in rows] == ["0", "2", "3"] and skipped == {"unreadable": 1}


def test_the_time_for_the_whole_archive_is_bounded(load, monkeypatch):
    monkeypatch.setattr(documents, "MAX_SECS", -1)
    with pytest.raises(IngestError, match="took over"):
        load(zip_bytes({"a.txt": "x"}))


@pytest.mark.parametrize(
    "head",
    [
        '<!DOCTYPE d [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;">]>',
        '<!DOCTYPE d SYSTEM "file:///etc/passwd">',
    ],
)
def test_a_word_document_with_a_dtd_is_not_parsed(load, head):
    with pytest.raises(IngestError, match="1 unreadable"):
        load(zip_bytes({"a.docx": docx_bytes(paragraph("x"), head)}))


def test_a_word_document_that_unpacks_too_large(load, monkeypatch):
    monkeypatch.setattr(documents, "MAX_XML_BYTES", 1000)
    with pytest.raises(IngestError, match="1 too large"):
        load(zip_bytes({"a.docx": docx_bytes(paragraph("x" * 2000))}))
