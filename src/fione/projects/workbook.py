"""What a workbook may make openpyxl hold, checked before openpyxl reads it.

openpyxl reads most parts whole into objects. Of a worksheet it frees only the rows it has
read, so a row of any width and anything outside the rows stay in memory. A part is known by
what names it, not by its own name. Fione reads the rows of one sheet, so two things openpyxl
does on opening a workbook are switched off below.
"""

import zipfile
from pathlib import Path
from xml.parsers import expat

from openpyxl.packaging.manifest import Manifest
from openpyxl.packaging.relationship import get_rels_path
from openpyxl.reader.excel import SHARED_STRINGS, ExcelReader, _find_workbook_part
from openpyxl.reader.workbook import WorkbookParser
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from openpyxl.xml.functions import fromstring

# It reads every sheet in search of its stated size and keeps all it passes, the whole sheet
# where none is stated. And it reads chart sheets, their drawings and every chart each time one
# is named, though no rows come from them.
ReadOnlyWorksheet._get_size = lambda self: None
ExcelReader.read_chartsheet = lambda self, sheet, rel: None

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
ROW_ELEMENTS = 200_000  # the cells of a row and what they hold, or the runs of a shared text
ROW_TEXT = 1 << 26  # characters of one, as the longest cell of a CSV file
ROW_ATTRIBUTES = 24  # of a row itself, which openpyxl keeps; programs write about a dozen
ROW_ATTRIBUTE_TEXT = 1000
# Of a sheet besides its rows (merged cells, links, formats), of the shared texts besides
# themselves, and of any other part.
OTHER_ELEMENTS = 500_000
TAG_BYTES = 1 << 20  # of one tag, comment or the like, which the parser holds whole
NAMES = 10_000  # different element and attribute names of a part, each kept while it is read
_SHEET_ROWS = 1_048_576
_CHUNK = 1 << 16

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
# openpyxl frees what it has read of these, and of nothing else
_ROW = f"{_MAIN} row"
_TEXT = f"{_MAIN} si"
# openpyxl keeps what these hold wherever they are in a sheet, so a row may not hold them
_OF_A_SHEET = frozenset(
    f"{_MAIN} {name}"
    for name in (
        "autoFilter col colBreaks conditionalFormatting customSheetViews dataValidations "
        "headerFooter hyperlinks legacyDrawing mergeCells pageMargins pageSetup printOptions "
        "rowBreaks scenarios sheetFormatPr sheetPr sheetProtection sheetViews tableParts"
    ).split()
)


class WorkbookError(Exception):
    """The workbook is refused; the message completes "could not read the Excel file: "."""


class WorkbookTooLarge(Exception):
    """The workbook unpacks, or its rows pad out, to more than the upload limit."""


def check_workbook(path: Path, max_bytes: int) -> None:
    """Refuse a workbook that unpacks past ``max_bytes`` or whose first sheet has rows of more
    cells than that once openpyxl pads them (``WorkbookTooLarge``), or one whose parts would
    take openpyxl far more memory than their size (``WorkbookError``)."""
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if sum(member.file_size for member in members) > max_bytes:
            raise WorkbookTooLarge
        for member in members:
            name = member.filename
            if name in _WHOLE_PARTS:
                _cap(member, WHOLE_PART_BYTES)
            elif name.endswith(".rels"):
                if member.file_size > RELS_PART_BYTES:
                    raise WorkbookError("a sheet has too many links")
            elif name.endswith(".xml") and not name.startswith("xl/worksheets/"):
                _cap(member, TEXTS_PART_BYTES)
        _check_parts(archive, max_bytes)


def _cap(member: zipfile.ZipInfo, cap: int) -> None:
    if member.file_size > cap:
        raise WorkbookError("its styles or other parts are too large")


def _check_parts(archive: zipfile.ZipFile, max_bytes: int) -> None:
    """Every part openpyxl parses, each checked before anything parses it."""
    names = set(archive.namelist())
    _check_part(archive, _CONTENT_TYPES)
    package = Manifest.from_tree(fromstring(archive.read(_CONTENT_TYPES)))
    book = _find_workbook_part(package).PartName[1:]
    for name in (book, get_rels_path(book)):
        _cap(archive.getinfo(name), WHOLE_PART_BYTES)
        _check_part(archive, name)
    for name in ("xl/styles.xml", "docProps/core.xml", "docProps/custom.xml"):
        if name in names:
            _check_part(archive, name)
    strings = package.find(SHARED_STRINGS)
    if strings is not None:  # may be any member
        _cap(archive.getinfo(strings.PartName[1:]), TEXTS_PART_BYTES)
        _check_part(archive, strings.PartName[1:], item=_TEXT)
    parser = WorkbookParser(archive, book, keep_links=False)
    parser.parse()
    sheets = [
        rel.target
        for _, rel in parser.find_sheets()
        if rel.target in names and "chartsheet" not in rel.Type  # openpyxl's own tests
    ]
    if len(sheets) != len(set(sheets)):  # its relationships would be read once for each
        raise WorkbookError("two sheets name the same part")
    for at, name in enumerate(sheets):
        rels = get_rels_path(name)
        if rels in names:
            _check_part(archive, rels)
        # the rows of the first sheet are the ones read
        _check_part(archive, name, item=_ROW, max_width=max_bytes if at == 0 else None)


def _row_number(reference: str | None, before: int) -> int:
    """The number openpyxl gives a row; 0 where it reads none and refuses the workbook."""
    if reference is None:
        return before + 1
    try:
        return int(reference)
    except ValueError:
        try:
            number = float(reference)
        except ValueError:
            return 0
        return int(number) if number.is_integer() else 0


def _column(reference: str) -> int:
    """The column openpyxl gives a cell of this reference; 0 where it reads none and refuses
    the workbook."""
    try:
        return coordinate_to_tuple(reference)[1]
    except ValueError:
        return 0


def _check_part(
    archive: zipfile.ZipFile, name: str, *, item: str | None = None, max_width: int | None = None
) -> None:
    """Read ``name`` through once: what the parser itself would hold of it, and what openpyxl
    keeps of it, which is all but the content of each ``item`` it frees.

    With ``max_width``, the widths of its rows are added up as openpyxl's read-only reader
    pads them: a row reaches to the column of its last cell, and one numbered below a row
    before it is left out. Every cell of them takes at least a byte of the CSV they are
    written to, so past ``max_width`` that would be refused too."""
    depth = item_depth = rows = 0
    cells = elements = text = other = other_text = 0
    row = width = after = 0
    reference = ""  # the last cell of the row that names its own, and the cells after it
    next_row = 1
    seen = False

    def doctype(_name, _system, _public, has_internal_subset) -> None:
        # Excel writes none, and one can repeat its entities into far more than the part's size
        if has_internal_subset:
            raise WorkbookError("a part declares a DTD")

    def touched(*_args) -> None:
        nonlocal seen
        seen = True

    def start(tag: str, attributes: dict) -> None:
        nonlocal depth, item_depth, rows, cells, elements, text, other, other_text, seen
        nonlocal row, reference, after
        seen = True
        if len(parser.intern) > NAMES:
            raise WorkbookError("a part uses too many different names")
        depth += 1
        size = sum(map(len, attributes.values()))
        if item_depth:
            if item == _ROW and (tag in _OF_A_SHEET or tag == _ROW):
                raise WorkbookError("a row holds what only a sheet may")
            elements += 1
            text += size
            if item == _ROW and depth == item_depth + 1:
                cells += 1
                if attributes.get("r"):  # any child is read as a cell
                    reference, after = attributes["r"], 0
                else:
                    after += 1
        elif tag == item:
            if item == _ROW:
                if len(attributes) > ROW_ATTRIBUTES or size > ROW_ATTRIBUTE_TEXT:
                    raise WorkbookError("a row holds too much")
                rows += 1
                row, reference, after = _row_number(attributes.get("r"), row), "", 0
            item_depth, cells, elements, text = depth, 0, 0, 0
        else:
            other += 1
            other_text += size
        check()

    def end(_tag: str) -> None:
        nonlocal depth, item_depth, seen, next_row, width
        seen = True
        if depth == item_depth:
            item_depth = 0
            if max_width is not None and row >= next_row:
                next_row = row + 1
                width += (_column(reference) if reference else 0) + after
                if width > max_width:
                    raise WorkbookTooLarge
        depth -= 1

    def data(value: str) -> None:
        nonlocal text, other_text, seen
        seen = True
        if item_depth:
            text += len(value)
        else:
            other_text += len(value)
        check()

    def check() -> None:
        if cells > ROW_CELLS:
            raise WorkbookError("a row has more cells than a sheet has columns")
        if elements > ROW_ELEMENTS or text > ROW_TEXT:
            raise WorkbookError(f"a {'row' if item == _ROW else 'text'} holds too much")
        if rows > _SHEET_ROWS:
            raise WorkbookError("more rows than a sheet holds")
        if other > OTHER_ELEMENTS:
            raise WorkbookError("a part holds too many elements")
        if item == _ROW and other_text > ROW_TEXT:
            raise WorkbookError("a sheet holds too much besides its rows")

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.DefaultHandler = touched
    with archive.open(name) as part:
        held = 0  # read since the parser last had something whole
        try:
            while chunk := part.read(_CHUNK):
                seen = False
                parser.Parse(chunk, False)
                held = 0 if seen else held + len(chunk)
                if held > TAG_BYTES:
                    raise WorkbookError("a part holds a tag too long")
            parser.Parse(b"", True)
        except expat.ExpatError:  # not XML, so openpyxl reads no more of it either
            return
