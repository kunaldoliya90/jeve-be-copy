"""The workbook package, read part by part: .xlsx/.xlsm sheet XML and .xlsb BIFF12 records.

Read from the zip rather than through openpyxl, as ``extract/pictures.py`` does and for the
same reasons: a read-only load exposes no notes, drawings, links or validations, and a full
load costs more than the rest of the scan. Every part comes out of a file a stranger
uploaded, so each is size-capped and any part declaring a document type or entity (what the
expansion attacks need) is refused before ``ElementTree`` sees it.

Only what a sign-off can hide in is kept: cell values, hyperlinks, list validations,
headers and footers, and the OLE objects anchored on a sheet.
"""

import io
import posixpath
import re
import struct
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final
from xml.etree import ElementTree

from review.utils.sheet_utils import column_index, column_letter

MAX_PART_BYTES: Final = 64 * 1024 * 1024
"""Per package part. The largest sheet seen is 4 MB; this still refuses one built to exhaust
memory. The gatekeeper has already refused a zip bomb by its compression ratio."""

_DECLARATION: Final = re.compile(rb"<!(?:doctype|entity)", re.IGNORECASE)
_UTF16_BOMS: Final = (b"\xff\xfe", b"\xfe\xff")
_XML_PROLOGUE: Final = re.compile(r"^<\?xml[^>]*\?>")
_SPREADSHEET_NS: Final = "spreadsheetml"
_CELL_REF: Final = re.compile(r"\$?([A-Z]{1,3})\$?(\d+)")

CellValue = str | float | bool
Cells = dict[tuple[int, int], CellValue]


def local(tag: str) -> str:
    """An element or attribute name without its namespace."""
    return tag.rsplit("}", 1)[-1]


def every(node: ElementTree.Element | None, name: str) -> list[ElementTree.Element]:
    """Every descendant (and the node itself) with this local name, whatever its namespace."""
    return [] if node is None else [n for n in node.iter() if local(n.tag) == name]


def attr(node: ElementTree.Element | None, name: str) -> str:
    """An attribute by local name, whatever namespace prefix this writer used."""
    if node is None:
        return ""
    return next((v for k, v in node.attrib.items() if local(k) == name), "")


def text_of(node: ElementTree.Element, name: str = "t") -> str:
    """The text of every ``name`` element under a node, run together."""
    return "".join(t.text or "" for t in every(node, name))


def safe_xml(data: bytes) -> bytes:
    """Refuse an oversized part or a declaration; normalise a UTF-16 part to UTF-8."""
    if len(data) > MAX_PART_BYTES:
        raise ValueError(f"a {len(data)} byte part is refused")
    if data[:2] in _UTF16_BOMS:
        data = _XML_PROLOGUE.sub("", data.decode("utf-16")).encode("utf-8")
    if _DECLARATION.search(data[:4096]):
        raise ValueError("a part declaring a document type or entity is refused")
    return data


def parse_xml(data: bytes) -> ElementTree.Element:
    """Parse one guarded part. External entities are off in CPython; declarations are refused."""
    return ElementTree.fromstring(safe_xml(data))  # noqa: S314 - guarded by safe_xml


def cell_ref(row: int, column: int) -> str:
    """(16, 3) -> 'C16'."""
    return f"{column_letter(column)}{row}"


def position(ref: str) -> tuple[int, int] | None:
    """'$C$16' -> (16, 3); None when it is not a cell reference."""
    match = _CELL_REF.fullmatch(ref.strip())
    return (int(match.group(2)), column_index(match.group(1))) if match else None


@dataclass(frozen=True, slots=True)
class Relationship:
    """One relationship of a part: its type's last segment and the part or URL it targets."""

    kind: str
    target: str
    external: bool


def read_member(archive: zipfile.ZipFile, part: str, cap: int = MAX_PART_BYTES) -> bytes:
    """One member's bytes. A missing, oversized, encrypted or unsupported member is a
    ``ValueError``: the zip module raises KeyError, RuntimeError and NotImplementedError for
    those, which are also what a defect in the scan raises, so they are translated here, at the
    one call that can raise them for a hostile file."""
    try:
        info = archive.getinfo(part)
    except KeyError as exc:
        raise ValueError(f"{part} is not in the package") from exc
    if info.file_size > cap:
        raise ValueError(f"{part} is larger than {cap} bytes")
    try:
        return archive.read(info)
    except (RuntimeError, NotImplementedError) as exc:
        raise ValueError(f"{part} cannot be read: {exc}") from exc


class Package:
    """The zip, with guarded reads and relationships resolved to part names."""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.zip = archive
        self.names = set(archive.namelist())

    def read(self, part: str) -> bytes:
        """One part's bytes, refused when it declares more than the cap."""
        return read_member(self.zip, part)

    def xml(self, part: str) -> ElementTree.Element:
        """One part, guarded and parsed."""
        return parse_xml(self.read(part))

    def size(self, part: str) -> int:
        """A part's declared size, 0 when the package lacks it."""
        return self.zip.getinfo(part).file_size if part in self.names else 0

    def rels(self, part: str) -> dict[str, Relationship]:
        """Id -> relationship, for one part ('' for the package itself)."""
        folder, name = posixpath.split(part)
        rels_part = posixpath.join(folder, "_rels", f"{name}.rels")
        found: dict[str, Relationship] = {}
        if rels_part not in self.names:
            return found
        for node in self.xml(rels_part):
            target = node.get("Target", "")
            external = node.get("TargetMode") == "External"
            if not external:
                target = target.replace("\\", "/")
                target = (
                    target.lstrip("/")
                    if target.startswith("/")
                    else posixpath.normpath(posixpath.join(folder, target))
                )
            kind = node.get("Type", "").rsplit("/", 1)[-1]
            found[node.get("Id", "")] = Relationship(kind, target, external)
        return found


# --- what one sheet carries ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Hyperlink:
    """A hyperlink on a cell: a relationship id for an external target, or a location."""

    ref: str
    rel_id: str
    location: str = ""
    tooltip: str = ""
    display: str = ""


@dataclass(frozen=True, slots=True)
class ListValidation:
    """A drop-down list on some cells: its options (.xlsb) or the formula naming them (.xlsx)."""

    blocks: list[str]
    options: list[str] | None = None
    formula: str = ""


@dataclass(frozen=True, slots=True)
class OleAnchor:
    """An embedded object as the sheet anchors it."""

    rel_id: str
    cell: str
    prog_id: str


@dataclass(slots=True)
class SheetParts:
    """Cell values plus the sheet elements a sign-off can hide in."""

    cells: Cells = field(default_factory=dict)
    hyperlinks: list[Hyperlink] = field(default_factory=list)
    formula_links: list[tuple[str, str]] = field(default_factory=list)
    """(cell, formula) for every =HYPERLINK(...)."""
    header_footers: list[tuple[str, str]] = field(default_factory=list)
    """(oddHeader | oddFooter | ..., the text with its &-codes)."""
    validations: list[ListValidation] = field(default_factory=list)
    ole_objects: list[OleAnchor] = field(default_factory=list)


# --- .xlsx / .xlsm ---------------------------------------------------------------------------


def shared_strings(data: bytes) -> list[str]:
    """The shared string table: each item's runs, never its phonetic (rPh) guides."""
    found: list[str] = []
    for item in parse_xml(data):
        runs = [item, *(r for r in item if local(r.tag) == "r")]
        found.append("".join((t.text or "") for run in runs for t in run if local(t.tag) == "t"))
    return found


def _number(text: str | None) -> float | None:
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _cell_value(cell: ElementTree.Element, strings: list[str]) -> tuple[CellValue | None, str]:
    """(value, formula) of one <c>, read as Excel cached it."""
    kind, value, formula, inline = cell.get("t"), None, "", ""
    for child in cell:
        name = local(child.tag)
        if name == "v":
            value = child.text
        elif name == "f":
            formula = child.text or ""
        elif name == "is":
            runs = [child, *(r for r in child if local(r.tag) == "r")]
            inline = "".join((t.text or "") for run in runs for t in run if local(t.tag) == "t")
    if kind == "s":
        index = int(value) if value and value.isdigit() else len(strings)
        return (strings[index] if index < len(strings) else None), formula
    if kind == "inlineStr":
        return inline, formula
    if kind in ("str", "d"):
        return value, formula
    if kind == "b":
        return value == "1", formula
    if kind == "e":
        return None, formula
    return _number(value), formula


def anchor_cell(node: ElementTree.Element | None) -> str:
    """The top-left cell of a drawing anchor (zero-based in the file), or '?'.

    The same cell ``extract/pictures.py`` gives a picture, so the two name it alike."""
    origin = next(iter(every(node, "from")), None)
    rows, columns = every(origin, "row"), every(origin, "col")
    if not rows or not columns:
        return "?"
    return cell_ref(int(rows[0].text or 0) + 1, int(columns[0].text or 0) + 1)


def read_sheet_xml(data: bytes, strings: list[str]) -> SheetParts:
    """One worksheet part, streamed: cells cleared as read so a 4 MB sheet stays small."""
    sheet = SheetParts()
    for _, node in ElementTree.iterparse(io.BytesIO(safe_xml(data)), events=("end",)):  # noqa: S314
        name, in_sheet = local(node.tag), _SPREADSHEET_NS in node.tag
        if name == "c" and in_sheet:
            value, formula = _cell_value(node, strings)
            where = position(node.get("r", ""))
            if where and value is not None and value != "":
                sheet.cells[where] = value
            if formula and "HYPERLINK" in formula.upper():
                sheet.formula_links.append((node.get("r", ""), formula))
            node.clear()
        elif name == "row" and in_sheet:
            node.clear()
        elif name == "hyperlink":
            sheet.hyperlinks.append(
                Hyperlink(
                    ref=node.get("ref", ""),
                    rel_id=attr(node, "id"),
                    location=node.get("location", ""),
                    tooltip=node.get("tooltip", ""),
                    display=node.get("display", ""),
                )
            )
        elif name == "dataValidation" and node.get("type") == "list":
            formula = next(("".join(x.itertext()) for x in node if local(x.tag) == "formula1"), "")
            sqref = node.get("sqref") or next(
                ("".join(x.itertext()) for x in node if local(x.tag) == "sqref"), ""
            )
            sheet.validations.append(ListValidation(blocks=sqref.split(), formula=formula))
        elif name == "headerFooter":
            sheet.header_footers += [(local(p.tag), p.text or "") for p in node if p.text]
        elif name == "oleObject":
            properties = next(iter(every(node, "objectPr")), None)
            sheet.ole_objects.append(
                OleAnchor(attr(node, "id"), anchor_cell(properties), node.get("progId", ""))
            )
    return sheet


# --- .xlsb (BIFF12) --------------------------------------------------------------------------

_NULL_STRING: Final = 0xFFFFFFFF
_REF_3D: Final = (0x3A, 0x5A, 0x7A)
_AREA_3D: Final = (0x3B, 0x5B, 0x7B)
_COLUMN_MASK: Final = 0x3FFF
_MAX_RECT_BLOCKS: Final = 5

# record types (MS-XLSB 2.3.2); 3 is an error cell, 11 a formula error
_ROW_HEADER: Final = 0
_CELL_RK: Final = 2
_CELL_BOOL: Final = 4
_CELL_REAL: Final = 5
_CELL_ST: Final = 6
_CELL_ISST: Final = 7
_FORMULA_STRING: Final = 8
_FORMULA_NUMBER: Final = 9
_FORMULA_BOOL: Final = 10
_CELL_LAST: Final = 11
_CELL_RICH_STRING: Final = 62
_SST_ITEM: Final = 19
_NAME: Final = 39
_DATA_VALIDATION: Final = 64
_WORKBOOK_PROPERTIES: Final = 153
_BUNDLE_SHEET: Final = 156
_EXTERN_SHEET: Final = 362
_HEADER_FOOTER: Final = 479
_HYPERLINK: Final = 494
_COMMENT_AUTHOR: Final = 632
_BEGIN_COMMENT: Final = 635
_COMMENT_TEXT: Final = 637
_HEADER_FOOTER_TAGS: Final = (
    "oddHeader",
    "oddFooter",
    "evenHeader",
    "evenFooter",
    "firstHeader",
    "firstFooter",
)
_LIST_TEXT: Final = re.compile(r"[\wÀ-ÿ ,'-]{3,}")


def records(data: bytes) -> Iterator[tuple[int, bytes]]:
    """(record type, payload) for every BIFF12 record; stops quietly at a truncated one."""
    i, end = 0, len(data)
    while i < end:
        first = data[i]
        i += 1
        kind = first & 0x7F
        if first & 0x80:
            if i >= end:
                return
            kind |= (data[i] & 0x7F) << 7
            i += 1
        size = shift = 0
        for _ in range(4):
            if i >= end:
                return
            byte = data[i]
            i += 1
            size |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        yield kind, data[i : i + size]
        i += size


def u32(data: bytes, offset: int) -> int:
    """A little-endian unsigned 32-bit integer."""
    return int(struct.unpack_from("<I", data, offset)[0])


def wide(data: bytes, offset: int) -> tuple[str | None, int]:
    """XLWideString / XLNullableWideString: a character count then UTF-16LE."""
    count = u32(data, offset)
    if count == _NULL_STRING:
        return None, offset + 4
    end = offset + 4 + 2 * count
    return data[offset + 4 : end].decode("utf-16-le", "replace"), end


def _rk(value: int) -> float:
    """RkNumber: bit 0 divides by 100; bit 1 means a 30-bit integer, else a truncated double."""
    if value & 2:
        number = float(value >> 2) - (float(1 << 30) if value & 0x80000000 else 0.0)
    else:
        number = float(struct.unpack("<d", struct.pack("<Q", (value & 0xFFFFFFFC) << 32))[0])
    return number / 100 if value & 1 else number


def xlsb_strings(data: bytes) -> list[str]:
    """The shared string table: each BrtSSTItem is a flags byte then the string."""
    return [wide(payload, 1)[0] or "" for kind, payload in records(data) if kind == _SST_ITEM]


@dataclass(frozen=True, slots=True)
class BookSheet:
    """A tab as the workbook part lists it. Hidden tabs are read like any other (D7)."""

    title: str
    rel_id: str


@dataclass(frozen=True, slots=True)
class BookName:
    """A defined name and the one cell it points at, when it points at one."""

    name: str
    sheet_index: int | None
    cell: tuple[int, int] | None


def xlsb_workbook(data: bytes) -> tuple[list[BookSheet], list[BookName], bool]:
    """Tabs, defined names (resolved through the extern-sheet table) and the 1904 flag."""
    sheets: list[BookSheet] = []
    raw_names: list[tuple[str, tuple[int, int, int] | None]] = []
    extern: list[tuple[int, int, int]] = []
    date1904 = False
    for kind, payload in records(data):
        if kind == _BUNDLE_SHEET:  # hsState, iTabID, strRelID, strName
            rel_id, offset = wide(payload, 8)
            title, _ = wide(payload, offset)
            sheets.append(BookSheet(title or "", rel_id or ""))
        elif kind == _WORKBOOK_PROPERTIES and len(payload) >= 4:
            date1904 = bool(u32(payload, 0) & 1)
        elif kind == _EXTERN_SHEET:  # cXti, then (iSupBook, itabFirst, itabLast) each
            extern = [
                struct.unpack_from("<Iii", payload, 4 + 12 * k) for k in range(u32(payload, 0))
            ]
        elif kind == _NAME:
            raw_names.append(_xlsb_name(payload))
    names = [
        BookName(name, extern[target[0]][1], target[1:])
        if target and target[0] < len(extern)
        else BookName(name, None, None)
        for name, target in raw_names
    ]
    return sheets, names, date1904


def _xlsb_name(payload: bytes) -> tuple[str, tuple[int, int, int] | None]:
    """BrtName: flags, chKey, itab, the name, then its parsed formula (one 3-D reference)."""
    name, offset = wide(payload, 9)
    try:
        size = u32(payload, offset)
        formula = payload[offset + 4 : offset + 4 + size]
        if formula and formula[0] in _REF_3D:
            ixti, row, column = struct.unpack_from("<HIH", formula, 1)
        elif formula and formula[0] in _AREA_3D:  # the area's first cell
            ixti, row, _, column, _ = struct.unpack_from("<HIIHH", formula, 1)
        else:
            return name or "", None
    except struct.error:
        return name or "", None
    return name or "", (ixti, row + 1, (column & _COLUMN_MASK) + 1)


def read_sheet_xlsb(data: bytes, strings: list[str]) -> SheetParts:
    """Cells, hyperlinks, header/footer and list validations from one BIFF12 worksheet."""
    sheet = SheetParts()
    row = 0
    for kind, payload in records(data):
        try:
            if kind == _ROW_HEADER:
                row = u32(payload, 0) + 1
            elif _CELL_RK <= kind <= _CELL_LAST or kind == _CELL_RICH_STRING:
                value = _xlsb_cell(kind, payload, strings)
                if value is not None and value != "":
                    sheet.cells[(row, u32(payload, 0) + 1)] = value
            elif kind == _HYPERLINK:  # rfx, relId, location, tooltip, display
                first_row, _, first_column, _ = struct.unpack_from("<IIII", payload, 0)
                rel_id, offset = wide(payload, 16)
                location, offset = wide(payload, offset)
                tooltip, offset = wide(payload, offset)
                display, _ = wide(payload, offset)
                sheet.hyperlinks.append(
                    Hyperlink(
                        cell_ref(first_row + 1, first_column + 1),
                        rel_id or "",
                        location or "",
                        tooltip or "",
                        display or "",
                    )
                )
            elif kind == _HEADER_FOOTER:  # flags, then six nullable strings
                offset = 2
                for tag in _HEADER_FOOTER_TAGS:
                    text, offset = wide(payload, offset)
                    if text:
                        sheet.header_footers.append((tag, text))
            elif kind == _DATA_VALIDATION:
                sheet.validations.append(_xlsb_validation(payload))
        except (struct.error, IndexError):
            continue
    return sheet


def _xlsb_cell(kind: int, payload: bytes, strings: list[str]) -> CellValue | None:
    if kind == _CELL_RK:
        return _rk(u32(payload, 8))
    if kind in (_CELL_BOOL, _FORMULA_BOOL):
        return bool(payload[8])
    if kind in (_CELL_REAL, _FORMULA_NUMBER):
        return float(struct.unpack_from("<d", payload, 8)[0])
    if kind in (_CELL_ST, _FORMULA_STRING):
        return wide(payload, 8)[0]
    if kind == _CELL_ISST:
        index = u32(payload, 8)
        return strings[index] if index < len(strings) else None
    if kind == _CELL_RICH_STRING:
        return wide(payload, 9)[0]
    return None  # an error cell


def _xlsb_validation(payload: bytes) -> ListValidation:
    """BrtDVal. A literal list is a string token that can start on an odd byte, so both
    alignments are decoded and the readable runs kept."""
    options = [
        option.strip()
        for half in (payload, payload[1:])
        for run in _LIST_TEXT.findall(half[: len(half) // 2 * 2].decode("utf-16-le", "ignore"))
        for option in run.split(",")
    ]
    count = min(u32(payload, 4), _MAX_RECT_BLOCKS)
    rects = [struct.unpack_from("<IIII", payload, 8 + 16 * k) for k in range(count)]
    blocks = [
        f"{cell_ref(top + 1, left + 1)}:{cell_ref(bottom + 1, right + 1)}"
        for top, bottom, left, right in rects
    ]
    return ListValidation(blocks=blocks, options=options)


def xlsb_comments(data: bytes) -> list[tuple[str, str, str]]:
    """(cell, author, text) from a BIFF12 comments part."""
    authors: list[str] = []
    found: list[tuple[str, str, str]] = []
    current: tuple[str, str] | None = None
    for kind, payload in records(data):
        if kind == _COMMENT_AUTHOR:
            authors.append(wide(payload, 0)[0] or "")
        elif kind == _BEGIN_COMMENT:  # iauth, rfx, guid
            author = u32(payload, 0)
            row, _, column, _ = struct.unpack_from("<IIII", payload, 4)
            current = (
                cell_ref(row + 1, column + 1),
                authors[author] if author < len(authors) else "",
            )
        elif kind == _COMMENT_TEXT and current:  # RichStr: flags, then the string
            found.append((current[0], current[1], wide(payload, 1)[0] or ""))
            current = None
    return found
