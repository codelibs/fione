"""What a workbook may make openpyxl hold, checked before openpyxl reads it.

openpyxl reads most parts whole into objects. Of a worksheet it frees only the rows it has
read, so a row of any width and anything outside the rows stay in memory. A part is known by
what names it, not by its own name.
"""

import zipfile
from pathlib import Path
from xml.parsers import expat

from openpyxl.packaging.manifest import Manifest
from openpyxl.packaging.relationship import get_dependents, get_rels_path
from openpyxl.reader.excel import SHARED_STRINGS, _find_workbook_part
from openpyxl.reader.workbook import WorkbookParser
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from openpyxl.xml.functions import fromstring

# openpyxl reads these parts whole into objects, which take far more than their text: 15 MB of
# styles took 2 GB of memory.
_WHOLE_PARTS = frozenset(
    {
        "[Content_Types].xml",
        "xl/workbook.xml",
        "xl/_rels/workbook.xml.rels",
        "xl/styles.xml",
        "docProps/core.xml",
        "docProps/custom.xml",
    }
)
_CONTENT_TYPES = "[Content_Types].xml"
WHOLE_PART_BYTES = 4 * 2**20  # styles of this size took about 400 MB of memory
TEXTS_PART_BYTES = 128 * 2**20  # any other XML outside the worksheets: the shared texts
RELS_PART_BYTES = 32 * 2**20  # the relationships of a sheet: a link each, some 200,000 of them

ROW_CELLS = 16_384  # the columns of a sheet
ROW_ELEMENTS = 200_000  # the cells of a row and what they hold
ROW_TEXT = 1 << 26  # characters of a row, as the longest cell of a CSV file
OTHER_ELEMENTS = 500_000  # of a sheet besides its rows: merged cells, links, formats
_SHEET_ROWS = 1_048_576
_CHUNK = 1 << 16

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_ROW = f"{_MAIN} row"


# As it opens a workbook, openpyxl reads every sheet in search of its stated size and keeps all
# it passes, the whole sheet where none is stated. Fione reads the rows themselves instead.
ReadOnlyWorksheet._get_size = lambda self: None


class WorkbookError(Exception):
    """The workbook is refused; the message completes "could not read the Excel file: "."""


class WorkbookTooLarge(Exception):
    """The workbook unpacks to more than the upload limit."""


class _Stop(Exception):
    """Enough of a part has been read."""


def check_workbook(path: Path, max_bytes: int) -> None:
    """Refuse a workbook that unpacks past ``max_bytes`` (``WorkbookTooLarge``), or one whose
    parts would take openpyxl far more memory than their size (``WorkbookError``)."""
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if sum(member.file_size for member in members) > max_bytes:
            raise WorkbookTooLarge
        for member in members:
            name = member.filename
            if name in _WHOLE_PARTS:
                _cap(member, WHOLE_PART_BYTES)
            elif name.endswith(".rels"):
                _cap(member, RELS_PART_BYTES)
            elif name.endswith(".xml") and not name.startswith("xl/worksheets/"):
                _cap(member, TEXTS_PART_BYTES)
        for member in members:  # openpyxl opens whichever parts the others name
            _refuse_dtd(archive, member)
        _check_named_parts(archive)


def _cap(member: zipfile.ZipInfo, cap: int) -> None:
    if member.file_size > cap:
        raise WorkbookError("its styles or other parts are too large")


def _refuse_dtd(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> None:
    """Excel writes no DTD of its own, and one can repeat its entities into far more than the
    part's size. A DTD that only names one elsewhere, as a picture's may, is never fetched."""

    def doctype(_name, _system, _public, has_internal_subset) -> None:
        if has_internal_subset:
            raise WorkbookError("a part declares a DTD")

    def root(*_args) -> None:
        raise _Stop  # a DTD only comes before the root element

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = root
    _feed(archive, member, parser)


def _feed(archive: zipfile.ZipFile, member, parser) -> None:
    with archive.open(member) as part:
        try:
            while chunk := part.read(_CHUNK):
                parser.Parse(chunk, False)
            parser.Parse(b"", True)
        except (_Stop, expat.ExpatError):  # not XML, so openpyxl reads no more of it either
            return


def _check_named_parts(archive: zipfile.ZipFile) -> None:
    """The parts openpyxl finds by name in other parts, which may be any member."""
    package = Manifest.from_tree(fromstring(archive.read(_CONTENT_TYPES)))
    strings = package.find(SHARED_STRINGS)
    if strings is not None:
        _cap(archive.getinfo(strings.PartName[1:]), TEXTS_PART_BYTES)
    book = _find_workbook_part(package).PartName[1:]
    for name in (book, get_rels_path(book)):
        _cap(archive.getinfo(name), WHOLE_PART_BYTES)
    parser = WorkbookParser(archive, book, keep_links=False)
    parser.parse()
    names = set(archive.namelist())
    sheets = {  # many sheets may name one part
        (rel.target, "chartsheet" in rel.Type)  # openpyxl's own test
        for _, rel in parser.find_sheets()
        if rel.target in names
    }
    for name, chart in sorted(sheets):
        if chart:
            _check_chart_sheet(archive, names, name)
        else:
            _check_sheet(archive, name)


def _check_chart_sheet(archive: zipfile.ZipFile, names: set[str], name: str) -> None:
    """openpyxl reads a chart sheet whole, and its drawings and their charts."""
    _cap(archive.getinfo(name), WHOLE_PART_BYTES)
    for drawing in _named_by(archive, names, name):
        _cap(archive.getinfo(drawing), WHOLE_PART_BYTES)
        for chart in _named_by(archive, names, drawing):
            _cap(archive.getinfo(chart), WHOLE_PART_BYTES)


def _named_by(archive: zipfile.ZipFile, names: set[str], part: str) -> list[str]:
    """The parts that the relationships of ``part`` name, but the pictures (read as bytes)."""
    rels = get_rels_path(part)
    if rels not in names:
        return []
    return [
        rel.target
        for rel in get_dependents(archive, rels)
        if rel.target in names and not rel.Type.endswith("/image")
    ]


def _check_sheet(archive: zipfile.ZipFile, name: str) -> None:
    depth = row_depth = rows = 0
    cells = elements = text = other = other_text = 0

    def start(tag: str, attributes: dict) -> None:
        nonlocal depth, row_depth, rows, cells, elements, text, other, other_text
        depth += 1
        size = sum(map(len, attributes.values()))
        if row_depth:
            elements += 1
            text += size
            cells += depth == row_depth + 1
        elif tag == _ROW:
            row_depth, cells, elements, text = depth, 0, 0, 0
            rows += 1
        else:
            other += 1
            other_text += size
        check()

    def end(_tag: str) -> None:
        nonlocal depth, row_depth
        if depth == row_depth:
            row_depth = 0
        depth -= 1

    def data(value: str) -> None:
        nonlocal text, other_text
        if row_depth:
            text += len(value)
        else:
            other_text += len(value)
        check()

    def check() -> None:
        if cells > ROW_CELLS:
            raise WorkbookError("a row has more cells than a sheet has columns")
        if elements > ROW_ELEMENTS or text > ROW_TEXT:
            raise WorkbookError("a row holds too much")
        if rows > _SHEET_ROWS:
            raise WorkbookError("more rows than a sheet holds")
        if other > OTHER_ELEMENTS or other_text > ROW_TEXT:
            raise WorkbookError("a sheet holds too much besides its rows")

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    _feed(archive, name, parser)
