"""A ZIP of documents as a table: one row per document, with its path in the archive, its top
folder (none for a file at the root) and its text.

The archive is untrusted. No entry is written to disk under its own name; the number of entries,
the size of each and of all of them (as really unpacked) and the text taken out are bounded; an
encrypted entry is not opened, nor is an archive inside the archive. PDFs are parsed in a
separate process (``pdf_text.py``) with a time limit for each file and, on Linux, a memory limit.
A file that cannot be read is counted by reason and the others are read.
"""

import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from xml.parsers import expat

import pyarrow as pa
import pyarrow.parquet as pq

MAX_ENTRIES = 10_000  # files of one archive
# The list of an archive's entries is read whole into objects: this holds 10,000 long names.
MAX_DIRECTORY_BYTES = 8 * 2**20
MAX_FILE_BYTES = 100 * 2**20  # one PDF or Word file, unpacked
# The text of one document, which is held several times over while it is read (4 bytes a
# character in the worst case).
MAX_TEXT_BYTES = 10 * 2**20
MAX_XML_BYTES = 20 * 2**20  # the body of one Word document, unpacked
MAX_AT_ONCE = 2  # archives read at the same time: each takes a thread and much of a processor
MAX_PDF_PAGES = 2_000
PDF_SECS = 60  # for one PDF
MAX_SECS = 240  # for the whole archive: within the 300 s a reverse proxy commonly waits
PDF_MEMORY_BYTES = 2 * 2**30  # of address space, for the process that parses PDFs
_GROUP_BYTES = 64 * 2**20  # of text held before it is written
_TEXT_SUFFIXES = (".txt", ".md", ".markdown")
_COMPRESSIONS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)  # the others unpack without a bound
_SCHEMA = pa.schema([("path", pa.string()), ("folder", pa.string()), ("text", pa.string())])
_SKIPPED_KEY = b"fione.skipped"  # in the metadata of the stored Parquet file
# The reasons a file is not read, with the words of a refusal.
REASONS = {
    "unsupported": "unsupported type",
    "encrypted": "encrypted",
    "unreadable": "unreadable",
    "no_text": "without text",
    "too_large": "too large",
    "timeout": "too slow to read",
}
_PDF_SCRIPT = Path(__file__).with_name("pdf_text.py")
_reading = threading.BoundedSemaphore(MAX_AT_ONCE)


class DocumentsError(Exception):
    """The archive is refused; the message is meant for the user and holds no name or text."""


class TooLarge(Exception):
    """What the archive holds is over the upload limit."""


class _Skip(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def check_directory(file: Path | BinaryIO) -> None:
    """Refuse a ZIP whose list of entries is too large to read, before it is read."""
    if isinstance(file, Path):
        with file.open("rb") as f:
            return check_directory(f)
    end = zipfile._EndRecData(file)  # what ZipFile itself reads first
    if end and end[zipfile._ECD_SIZE] > MAX_DIRECTORY_BYTES:
        raise DocumentsError(f"the zip file holds more than {MAX_ENTRIES:,} files")


def _name(info: zipfile.ZipInfo) -> str:
    """The path of an entry. A name not marked as UTF-8 is read by ``zipfile`` as cp437: it is
    UTF-8 (macOS) or cp932 (Japanese Windows) far more often."""
    name = info.filename
    if not info.flag_bits & 0x800 and name == info.orig_filename:
        raw = name.encode("cp437")
        for encoding in ("utf-8", "cp932"):
            try:
                name = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                pass
    return unicodedata.normalize("NFC", name)


def _is_clutter(parts: list[str]) -> bool:
    """Whether the path is a file that the system or an editor added, not a document."""
    return (
        any(part.startswith(".") or part == "__MACOSX" for part in parts)
        or parts[-1].startswith("~$")
        or parts[-1].lower() in ("thumbs.db", "desktop.ini")
    )


def _entries(archive: zipfile.ZipFile) -> list[tuple[str, zipfile.ZipInfo]]:
    """The (path, entry) of every file of the archive, directories and clutter left out. A folder
    that holds every one of them (what compressing a folder makes) is not part of the paths."""
    found = []
    for info in archive.infolist():
        name = _name(info)
        if name.endswith(("/", "\\")):
            continue
        parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".", "..")]
        if parts and not _is_clutter(parts):
            found.append(("/".join(parts), info))
    if len(found) > MAX_ENTRIES:
        raise DocumentsError(f"the zip file holds more than {MAX_ENTRIES:,} files")
    tops = {name.partition("/")[0] for name, _ in found}
    if len(tops) == 1 and all("/" in name for name, _ in found):
        found = [(name.partition("/")[2], info) for name, info in found]
    return found


class _Total:
    """What an archive has had unpacked. An entry is counted before it is unpacked, by the size
    it declares, which ``zipfile`` never reads past: one that then turns out to be damaged, or
    listed many times over, has been paid for."""

    def __init__(self, max_bytes: int):
        self.left = max_bytes

    def take(self, size: int) -> None:
        self.left -= size
        if self.left < 0:
            raise TooLarge


def _unpack(archive: zipfile.ZipFile, info: zipfile.ZipInfo, cap: int, total: _Total) -> bytes:
    """The bytes of an entry, ``cap`` at most."""
    if info.flag_bits & 0x1:
        raise _Skip("encrypted")
    if info.file_size > cap:
        raise _Skip("too_large")
    if info.compress_type not in _COMPRESSIONS:
        raise _Skip("unreadable")
    total.take(info.file_size)
    try:
        with archive.open(info) as f:
            data = f.read(cap + 1)
    except Exception as e:  # a damaged entry raises many types
        if isinstance(e, OSError) and e.errno:  # the disk, not the file
            raise
        raise _Skip("unreadable") from e
    if len(data) > cap:
        raise _Skip("too_large")
    return data


def _document_xml_text(xml: bytes) -> str:
    """The text of the body of a Word document. A DTD, which Word writes none of, is refused, so
    no entity is ever expanded."""
    text: list[str] = []
    runs = fallbacks = 0
    in_text = False

    def doctype(*_args) -> None:
        raise _Skip("unreadable")

    def start(name: str, _attributes) -> None:
        nonlocal runs, fallbacks, in_text
        space, _, tag = name.rpartition(" ")
        if tag == "Fallback":  # the same content again, for older programs
            fallbacks += 1
        if fallbacks or "wordprocessingml" not in space:
            return
        if tag == "r":
            runs += 1
        elif tag == "t":
            in_text = True
        elif runs and tag == "tab":  # outside a run it is a tab stop of the paragraph's style
            text.append("\t")
        elif runs and tag in ("br", "cr"):
            text.append("\n")

    def end(name: str) -> None:
        nonlocal runs, fallbacks, in_text
        space, _, tag = name.rpartition(" ")
        if tag == "Fallback":
            fallbacks -= 1
        elif fallbacks or "wordprocessingml" not in space:
            return
        elif tag == "r":
            runs -= 1
        elif tag == "t":
            in_text = False
        elif tag == "p":
            text.append("\n")

    def data(value: str) -> None:
        if in_text and not fallbacks:
            text.append(value)

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.Parse(xml, True)
    return "".join(text)


def _docx_text(data: bytes, total: _Total) -> str:
    try:
        check_directory(io.BytesIO(data))
        with zipfile.ZipFile(io.BytesIO(data)) as document:
            body = document.getinfo("word/document.xml")
            xml = _unpack(document, body, MAX_XML_BYTES, total)
        return _document_xml_text(xml)
    except (_Skip, TooLarge, MemoryError):
        raise
    except DocumentsError:
        raise _Skip("too_large") from None
    except Exception as e:  # not a ZIP, no document.xml, XML that does not parse
        raise _Skip("unreadable") from e


def _slow() -> DocumentsError:
    return DocumentsError(
        f"reading the documents took over {MAX_SECS // 60} minutes; upload fewer at a time"
    )


def _pdf_texts(folder: Path, count: int, max_bytes: int, deadline: float) -> Iterator[dict]:
    """``{"status": ..., "text": ...}`` for each of ``folder``'s PDFs ``0.pdf`` to
    ``<count - 1>.pdf``, parsed in another process. A PDF that ends it (out of memory, a crash)
    is unreadable and a fresh process reads the ones after it."""
    done = 0
    out = folder / "out"
    limits = (MAX_PDF_PAGES, PDF_SECS, MAX_TEXT_BYTES, max_bytes, PDF_MEMORY_BYTES)
    while done < count:
        left = deadline - time.monotonic()
        if left <= 0:
            raise _slow()
        with out.open("wb") as f:
            proc = subprocess.Popen(
                [sys.executable, "-I", str(_PDF_SCRIPT), str(folder), str(done), str(count)]
                + [str(limit) for limit in limits],
                stdin=subprocess.DEVNULL,
                stdout=f,
                stderr=subprocess.DEVNULL,
                cwd=folder,
                env={"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"},
                start_new_session=True,
            )
            try:
                proc.wait(timeout=left)
            except subprocess.TimeoutExpired:
                raise _slow() from None
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait()
        with out.open("rb") as f:
            if f.readline() != b"ready\n":  # not the file's fault: the server cannot parse PDFs
                raise RuntimeError(f"the PDF process did not start (exit code {proc.returncode})")
            for line in f:
                if not line.endswith(b"\n"):  # cut where the process ended
                    break
                done += 1
                yield json.loads(line)
        if done < count:
            done += 1
            yield {"status": "unreadable"}


class _Rows:
    """The Parquet file of the documents, written as they are read."""

    def __init__(self, writer: pq.ParquetWriter, max_bytes: int):
        self.writer, self.max_bytes = writer, max_bytes
        self.count, self.bytes, self.held = 0, 0, 0
        self.rows: list[dict] = []

    def add(self, path: str, text: str) -> None:
        text = text.replace("\r\n", "\n").strip()
        if not text:
            raise _Skip("no_text")
        size = len(text.encode())
        if size > MAX_TEXT_BYTES:
            raise _Skip("too_large")
        self.bytes += size
        if self.bytes > self.max_bytes:
            raise TooLarge
        folder = path.split("/", 1)[0] if "/" in path else None
        self.rows.append({"path": path, "folder": folder, "text": text})
        self.count += 1
        self.held += size
        if self.held >= _GROUP_BYTES:
            self.flush()

    def flush(self) -> None:
        if self.rows:
            self.writer.write_table(pa.Table.from_pylist(self.rows, _SCHEMA))
            self.rows, self.held = [], 0


def convert(
    path: Path, out: Path, work: Path, max_bytes: int, decode: Callable[[bytes], str | None]
) -> tuple[int, pa.Schema]:
    """Write the documents of the ZIP at ``path`` as Parquet to ``out`` (PDFs after the others),
    with what was not read in its metadata (see ``skipped``). ``decode`` reads a text file, or
    gives None for one whose encoding it cannot tell. ``work`` is a scratch directory. At most
    ``MAX_AT_ONCE`` archives are read at a time; another is refused."""
    if not _reading.acquire(blocking=False):
        raise DocumentsError("other ZIP files of documents are being read; try again shortly")
    try:
        return _convert(path, out, work, max_bytes, decode)
    finally:
        _reading.release()


def _convert(
    path: Path, out: Path, work: Path, max_bytes: int, decode: Callable[[bytes], str | None]
) -> tuple[int, pa.Schema]:
    deadline = time.monotonic() + MAX_SECS
    not_read: Counter[str] = Counter()
    pdfs: list[str] = []  # the path of each PDF, saved as <its index>.pdf
    folder = work / "pdf"
    folder.mkdir()
    total = _Total(max_bytes)
    with pq.ParquetWriter(out, _SCHEMA) as writer:
        rows = _Rows(writer, max_bytes)
        try:
            archive = zipfile.ZipFile(path)
        except Exception as e:  # many types on a damaged archive
            raise DocumentsError("could not read the zip file: it is damaged or cut short") from e
        with archive:
            for name, info in _entries(archive):
                if time.monotonic() > deadline:
                    raise _slow()
                suffix = PurePosixPath(name).suffix.lower()
                try:
                    if suffix not in (*_TEXT_SUFFIXES, ".pdf", ".docx"):
                        raise _Skip("unsupported")
                    cap = MAX_TEXT_BYTES if suffix in _TEXT_SUFFIXES else MAX_FILE_BYTES
                    data = _unpack(archive, info, cap, total)
                    if suffix == ".pdf":
                        (folder / f"{len(pdfs)}.pdf").write_bytes(data)
                        pdfs.append(name)
                    elif suffix == ".docx":
                        rows.add(name, _docx_text(data, total))
                    else:
                        text = decode(data)
                        if text is None or "\0" in text:
                            raise _Skip("unreadable")
                        rows.add(name, text)
                except _Skip as skip:
                    not_read[skip.reason] += 1
        for name, found in zip(
            pdfs, _pdf_texts(folder, len(pdfs), max_bytes, deadline), strict=True
        ):
            try:
                if found["status"] == "over":
                    raise TooLarge
                if found["status"] != "ok":
                    raise _Skip(found["status"])
                rows.add(name, found["text"])
            except _Skip as skip:
                not_read[skip.reason] += 1
        rows.flush()
        if not rows.count:
            counts = ", ".join(f"{n} {REASONS[reason]}" for reason, n in not_read.most_common())
            detail = f" (not read: {counts})" if counts else ""
            raise DocumentsError(f"the zip file holds no document that can be read{detail}")
        if not_read:
            writer.add_key_value_metadata({_SKIPPED_KEY: json.dumps(dict(not_read))})
    return rows.count, _SCHEMA


def skipped(file: BinaryIO) -> dict[str, int]:
    """The files of the archive that the dataset stored in ``file`` (Parquet) left out, counted
    by reason (a key of ``REASONS``); empty for any other dataset."""
    found = (pq.ParquetFile(file).metadata.metadata or {}).get(_SKIPPED_KEY)
    return json.loads(found) if found else {}
