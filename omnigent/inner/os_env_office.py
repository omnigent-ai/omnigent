"""Bounded text reads of Office Open XML documents for ``sys_os_read``.

``.docx``, ``.xlsx`` and ``.pptx`` files are zip archives of XML parts, so they
are read with the standard library only. A read returns one window of the
document as text: paragraphs for Word, rows of one sheet for Excel, slides for
PowerPoint. Every result reports the document's total size and whether it was
cut, so the agent can page through instead of guessing.

Archives come from untrusted uploads: every part is read through a byte cap,
so a zip bomb fails with an error instead of exhausting memory.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO
from xml.etree import ElementTree

from omnigent.util.json_types import JsonObject, JsonValue

# Characters of document text one read returns, about 25k tokens.
MAX_DOCUMENT_CHARS = 100_000
# Decompressed bytes read from one archive part before the read fails.
MAX_PART_BYTES = 64 * 1024 * 1024
# Headings listed in a Word result so the agent can jump to a section.
MAX_LISTED_HEADINGS = 200

_DOCUMENT_FORMATS: dict[str, str] = {
    ".docx": "docx",
    ".docm": "docx",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",
    ".pptx": "pptx",
    ".pptm": "pptx",
}

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

_CELL_REF = re.compile(r"^([A-Z]+)(\d+)$")
_HEADING_STYLE = re.compile(r"^heading\s*(\d)$", re.IGNORECASE)
# Built-in number formats that display a date or time.
_BUILTIN_DATE_FORMATS = frozenset({*range(14, 23), *range(27, 37), 45, 46, 47, *range(50, 59)})
_FORMAT_LITERALS = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]')


class DocumentReadError(Exception):
    """The archive is not a readable Office document."""


@dataclass(frozen=True)
class _Unit:
    """One addressable piece of a document: a paragraph, row or slide."""

    index: int
    text: str


def document_format(path: Path) -> str | None:
    """:returns: ``"docx"``, ``"xlsx"`` or ``"pptx"`` by extension, else ``None``."""
    return _DOCUMENT_FORMATS.get(path.suffix.lower())


def read_document(
    path: Path,
    document_kind: str,
    offset: int,
    limit: int | None,
    sheet: str | None = None,
) -> JsonObject:
    """Read one window of an Office document as text.

    :param path: The document on disk.
    :param document_kind: ``"docx"``, ``"xlsx"`` or ``"pptx"``.
    :param offset: First unit to return: paragraph, sheet row number or slide.
    :param limit: Units to return at most; ``None`` for no unit cap.
    :param sheet: Excel sheet name; the first sheet when ``None``.
    :returns: An OpResult with ``content``, the window, and the document's size,
        or ``{"error": ...}`` when the file cannot be read.
    """
    if sheet is not None and document_kind != "xlsx":
        return {"error": "sheet applies only to .xlsx files"}
    if not zipfile.is_zipfile(path):
        return {
            "error": (
                f"{path.name} is not an Office Open XML archive. It may be "
                "password-protected or in a legacy format."
            )
        }
    try:
        with zipfile.ZipFile(path) as archive:
            if document_kind == "docx":
                return _read_docx(archive, path, offset, limit)
            if document_kind == "xlsx":
                return _read_xlsx(archive, path, offset, limit, sheet)
            return _read_pptx(archive, path, offset, limit)
    except (DocumentReadError, zipfile.BadZipFile, ElementTree.ParseError, ValueError) as exc:
        return {"error": f"Could not read {path.name}: {exc}"}


# ── Archive access ────────────────────────────────────────────


class _CappedReader:
    """A file-like view of an archive part that fails past *cap* bytes."""

    def __init__(self, stream: IO[bytes], name: str, cap: int) -> None:
        self._stream = stream
        self._name = name
        self._remaining = cap

    def read(self, size: int = -1) -> bytes:
        want = self._remaining + 1 if size < 0 else min(size, self._remaining + 1)
        data = self._stream.read(want)
        self._remaining -= len(data)
        if self._remaining < 0:
            raise DocumentReadError(f"{self._name} is larger than {MAX_PART_BYTES} bytes")
        return data


def _open_part(archive: zipfile.ZipFile, name: str) -> _CappedReader:
    try:
        stream = archive.open(name)
    except KeyError as exc:
        raise DocumentReadError(f"missing part {name}") from exc
    return _CappedReader(stream, name, MAX_PART_BYTES)


def _parse_part(archive: zipfile.ZipFile, name: str) -> ElementTree.Element:
    return ElementTree.parse(_open_part(archive, name)).getroot()


def _has_part(archive: zipfile.ZipFile, name: str) -> bool:
    try:
        archive.getinfo(name)
    except KeyError:
        return False
    return True


def _relationships(archive: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """Map relationship ids of *part* to ``(type, archive path)``."""
    folder, filename = posixpath.split(part)
    rels_name = posixpath.join(folder, "_rels", f"{filename}.rels")
    if not _has_part(archive, rels_name):
        return {}
    targets: dict[str, tuple[str, str]] = {}
    for rel in _parse_part(archive, rels_name).iter(f"{_PKG_REL}Relationship"):
        target = rel.get("Target", "")
        if rel.get("TargetMode") == "External" or not target:
            continue
        resolved = target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target)
        targets[rel.get("Id", "")] = (rel.get("Type", ""), posixpath.normpath(resolved))
    return targets


# ── Windowing ─────────────────────────────────────────────────


def _window(units: list[_Unit], offset: int, limit: int | None, unit_name: str) -> JsonObject:
    """Select units from *offset*, within *limit* and the character budget.

    :returns: The window fields of the result. ``next_offset`` is present when
        units remain after the returned ones.
    """
    window_end = None if limit is None else offset + limit
    selected = [
        unit
        for unit in units
        if unit.index >= offset and (window_end is None or unit.index < window_end)
    ]
    parts: list[str] = []
    used = 0
    last_index = offset - 1
    cut_within_unit = False
    for unit in selected:
        text = unit.text
        if used + len(text) > MAX_DOCUMENT_CHARS:
            if parts:
                break
            # A single unit over the budget is cut so the read still progresses.
            text = text[:MAX_DOCUMENT_CHARS] + "\n[... cut at the read size limit]"
            cut_within_unit = True
        parts.append(text)
        used += len(text) + 1
        last_index = unit.index
    remaining = [unit.index for unit in units if unit.index > last_index]
    stopped_early = len(parts) < len(selected)
    fields: JsonObject = {
        "content": "\n".join(parts),
        "encoding": "utf-8",
        "unit": unit_name,
        "offset": offset,
        "limit": limit,
        "returned": len(parts),
        "truncated": stopped_early or cut_within_unit,
    }
    if remaining:
        fields["next_offset"] = remaining[0]
    return fields


def _paging_note(fields: JsonObject, total_label: str) -> str:
    next_offset = fields.get("next_offset")
    if fields["returned"] == 0:
        return f"Nothing at offset {fields['offset']}; the document has {total_label}."
    if next_offset is None:
        return f"Read to the end; the document has {total_label}."
    reason = " (read size limit reached)" if fields["truncated"] else ""
    return (
        f"The document has {total_label}. More remains{reason}: "
        f"call sys_os_read again with offset={next_offset}."
    )


# ── Word ──────────────────────────────────────────────────────


def _word_text(element: ElementTree.Element) -> str:
    pieces: list[str] = []
    for node in element.iter():
        if node.tag == f"{_W}t" and node.text:
            pieces.append(node.text)
        elif node.tag == f"{_W}tab":
            pieces.append("\t")
        elif node.tag in (f"{_W}br", f"{_W}cr"):
            pieces.append("\n")
    return "".join(pieces).strip()


def _outline_level(properties: ElementTree.Element | None) -> int | None:
    """:returns: The 1-based heading level of an ``outlineLvl``, if it is a heading."""
    node = properties.find(f"{_W}outlineLvl") if properties is not None else None
    value = node.get(f"{_W}val", "") if node is not None else ""
    # Level 9 is Word's "body text" outline level.
    return int(value) + 1 if value.isdigit() and int(value) < 9 else None


def _heading_styles(archive: zipfile.ZipFile) -> dict[str, int]:
    """Map Word style ids to heading levels, from their names or outline levels."""
    if not _has_part(archive, "word/styles.xml"):
        return {}
    levels: dict[str, int] = {}
    for style in _parse_part(archive, "word/styles.xml").iter(f"{_W}style"):
        style_id = style.get(f"{_W}styleId")
        if style_id is None:
            continue
        name_node = style.find(f"{_W}name")
        name = name_node.get(f"{_W}val", "") if name_node is not None else ""
        if match := _HEADING_STYLE.match(name):
            levels[style_id] = int(match.group(1))
        elif name.lower() == "title":
            levels[style_id] = 1
        elif (level := _outline_level(style.find(f"{_W}pPr"))) is not None:
            levels[style_id] = level
    return levels


def _paragraph_heading_level(paragraph: ElementTree.Element, styles: dict[str, int]) -> int | None:
    properties = paragraph.find(f"{_W}pPr")
    if properties is None:
        return None
    if (level := _outline_level(properties)) is not None:
        return level
    style = properties.find(f"{_W}pStyle")
    return styles.get(style.get(f"{_W}val", "")) if style is not None else None


def _word_blocks(body: ElementTree.Element) -> Iterator[ElementTree.Element]:
    """Yield body paragraphs and tables in order, looking inside content controls."""
    for child in body:
        if child.tag in (f"{_W}p", f"{_W}tbl"):
            yield child
        elif child.tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                yield from _word_blocks(content)


def _read_docx(archive: zipfile.ZipFile, path: Path, offset: int, limit: int | None) -> JsonObject:
    body = _parse_part(archive, "word/document.xml").find(f"{_W}body")
    if body is None:
        raise DocumentReadError("word/document.xml has no body")
    styles = _heading_styles(archive)
    units: list[_Unit] = []
    headings: list[JsonValue] = []
    for block in _word_blocks(body):
        if block.tag == f"{_W}tbl":
            for row in block.iter(f"{_W}tr"):
                cells = [_word_text(cell) for cell in row.findall(f"{_W}tc")]
                if any(cells):
                    units.append(_Unit(len(units) + 1, "| " + " | ".join(cells) + " |"))
            continue
        text = _word_text(block)
        if not text:
            continue
        level = _paragraph_heading_level(block, styles)
        if level is not None:
            if len(headings) < MAX_LISTED_HEADINGS:
                headings.append({"paragraph": len(units) + 1, "level": level, "text": text})
            text = "#" * min(level, 6) + " " + text
        elif block.find(f"{_W}pPr/{_W}numPr") is not None:
            text = "- " + text
        units.append(_Unit(len(units) + 1, text))
    fields = _window(units, offset, limit, "paragraph")
    return {
        "path": str(path),
        "format": "docx",
        **fields,
        "total": len(units),
        "headings": headings,
        "note": _paging_note(fields, f"{len(units)} paragraphs"),
    }


# ── PowerPoint ────────────────────────────────────────────────


def _drawing_paragraphs(element: ElementTree.Element) -> list[str]:
    lines: list[str] = []
    for paragraph in element.iter(f"{_A}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{_A}t")).strip()
        if text:
            lines.append(text)
    return lines


def _notes_text(archive: zipfile.ZipFile, notes_part: str) -> str:
    lines: list[str] = []
    for shape in _parse_part(archive, notes_part).iter(f"{_P}sp"):
        placeholder = shape.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
        if placeholder is not None and placeholder.get("type") == "body":
            lines.extend(_drawing_paragraphs(shape))
    return "\n".join(lines)


def _slide_text(archive: zipfile.ZipFile, slide_part: str, number: int, total: int) -> str:
    slide = _parse_part(archive, slide_part)
    hidden = " (hidden)" if slide.get("show") == "0" else ""
    lines = [f"--- slide {number} of {total}{hidden} ---"]
    lines.extend(_drawing_paragraphs(slide) or ["(no text)"])
    notes_part = next(
        (
            target
            for kind, target in _relationships(archive, slide_part).values()
            if kind.endswith("/notesSlide")
        ),
        None,
    )
    if notes_part is not None and _has_part(archive, notes_part):
        if notes := _notes_text(archive, notes_part):
            lines.append(f"Notes:\n{notes}")
    return "\n".join(lines)


def _read_pptx(archive: zipfile.ZipFile, path: Path, offset: int, limit: int | None) -> JsonObject:
    presentation_part = "ppt/presentation.xml"
    presentation = _parse_part(archive, presentation_part)
    rels = _relationships(archive, presentation_part)
    slide_parts = [
        rels[rel_id][1]
        for slide_id in presentation.iter(f"{_P}sldId")
        if (rel_id := slide_id.get(f"{_R}id", "")) in rels
    ]
    total = len(slide_parts)
    window_end = None if limit is None else offset + limit
    units = [
        # Slides outside the window are not parsed; they only keep paging accurate.
        _Unit(number, "")
        if number < offset or (window_end is not None and number >= window_end)
        else _Unit(number, _slide_text(archive, slide_part, number, total))
        for number, slide_part in enumerate(slide_parts, start=1)
    ]
    fields = _window(units, offset, limit, "slide")
    return {
        "path": str(path),
        "format": "pptx",
        **fields,
        "total": total,
        "note": _paging_note(fields, f"{total} slides"),
    }


# ── Excel ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class _SheetInfo:
    name: str
    part: str
    hidden: bool


@dataclass(frozen=True)
class _CellFormatting:
    strings: list[str]
    date_styles: set[int]
    date1904: bool


def _string_item_text(item: ElementTree.Element) -> str:
    # Phonetic runs (rPh) annotate the text and are not part of it.
    pieces = [node.text or "" for node in item.findall(f"{_S}t")]
    pieces.extend(node.text or "" for node in item.findall(f"{_S}r/{_S}t"))
    return "".join(pieces)


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if not _has_part(archive, "xl/sharedStrings.xml"):
        return []
    root = _parse_part(archive, "xl/sharedStrings.xml")
    return [_string_item_text(item) for item in root.findall(f"{_S}si")]


def _is_date_format_code(code: str) -> bool:
    stripped = _FORMAT_LITERALS.sub("", code).lower()
    return stripped != "general" and any(token in stripped for token in "dmyhs")


def _date_styles(archive: zipfile.ZipFile) -> set[int]:
    """:returns: Indexes of cell styles that display numbers as dates."""
    if not _has_part(archive, "xl/styles.xml"):
        return set()
    root = _parse_part(archive, "xl/styles.xml")
    custom_dates = {
        int(fmt.get("numFmtId", "-1"))
        for fmt in root.iter(f"{_S}numFmt")
        if _is_date_format_code(fmt.get("formatCode", ""))
    }
    cell_formats = root.find(f"{_S}cellXfs")
    if cell_formats is None:
        return set()
    return {
        index
        for index, xf in enumerate(cell_formats.findall(f"{_S}xf"))
        if (fmt_id := int(xf.get("numFmtId", "0"))) in _BUILTIN_DATE_FORMATS
        or fmt_id in custom_dates
    }


def _number_text(value: float) -> str:
    return str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)


def _excel_serial_to_text(serial: float, date1904: bool) -> str:
    # Excel dates are wall-clock values; UTC only keeps the arithmetic free of DST.
    epoch = datetime(1904, 1, 1, tzinfo=UTC) if date1904 else datetime(1899, 12, 30, tzinfo=UTC)
    try:
        moment = epoch + timedelta(days=serial)
    except OverflowError:
        return _number_text(serial)
    if serial.is_integer():
        return moment.date().isoformat()
    if 0 <= serial < 1:
        return moment.time().isoformat(timespec="seconds")
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _column_index(letters: str) -> int:
    index = 0
    for letter in letters:
        index = index * 26 + (ord(letter) - ord("A") + 1)
    return index


def _column_letters(index: int) -> str:
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _cell_text(cell: ElementTree.Element, formatting: _CellFormatting) -> str:
    cell_type = cell.get("t", "n")
    if cell_type == "inlineStr":
        item = cell.find(f"{_S}is")
        return _string_item_text(item) if item is not None else ""
    value_node = cell.find(f"{_S}v")
    value = value_node.text if value_node is not None and value_node.text else ""
    if not value:
        return ""
    if cell_type == "s":
        index = int(value) if value.isdigit() else -1
        return formatting.strings[index] if 0 <= index < len(formatting.strings) else ""
    if cell_type == "b":
        return "TRUE" if value == "1" else "FALSE"
    if cell_type in ("str", "e", "d"):
        return value
    try:
        number = float(value)
    except ValueError:
        return value
    if int(cell.get("s", "0")) in formatting.date_styles:
        return _excel_serial_to_text(number, formatting.date1904)
    return _number_text(number)


def _workbook_sheets(archive: zipfile.ZipFile) -> tuple[list[_SheetInfo], bool]:
    """:returns: The workbook's sheets in tab order, and whether it uses 1904 dates."""
    workbook_part = "xl/workbook.xml"
    workbook = _parse_part(archive, workbook_part)
    rels = _relationships(archive, workbook_part)
    properties = workbook.find(f"{_S}workbookPr")
    date1904 = properties is not None and properties.get("date1904") in ("1", "true")
    sheets = [
        _SheetInfo(
            name=sheet.get("name", ""),
            part=rels[rel_id][1],
            hidden=sheet.get("state", "visible") != "visible",
        )
        for sheet in workbook.iter(f"{_S}sheet")
        if (rel_id := sheet.get(f"{_R}id", "")) in rels
    ]
    return sheets, date1904


def _sheet_rows(
    archive: zipfile.ZipFile, part: str, formatting: _CellFormatting
) -> tuple[list[_Unit], str | None]:
    """Stream a worksheet into one unit per non-empty row.

    :returns: The rows, each line led by its row number, and the sheet's
        declared used range if it has one.
    """
    used_range: str | None = None
    rows: list[_Unit] = []
    row_number = 0
    for _, element in ElementTree.iterparse(_open_part(archive, part)):
        if element.tag == f"{_S}dimension":
            used_range = element.get("ref")
        elif element.tag == f"{_S}row":
            row_number = int(element.get("r", row_number + 1))
            cells: dict[int, str] = {}
            column = 0
            for cell in element.findall(f"{_S}c"):
                match = _CELL_REF.match(cell.get("r", ""))
                column = _column_index(match.group(1)) if match else column + 1
                if text := _cell_text(cell, formatting):
                    cells[column] = text.replace("\t", " ").replace("\n", " ")
            if cells:
                values = [cells.get(column, "") for column in range(1, max(cells) + 1)]
                rows.append(_Unit(row_number, "\t".join([str(row_number), *values])))
            element.clear()
    return rows, used_range


def _read_xlsx(
    archive: zipfile.ZipFile,
    path: Path,
    offset: int,
    limit: int | None,
    sheet: str | None,
) -> JsonObject:
    sheets, date1904 = _workbook_sheets(archive)
    if not sheets:
        raise DocumentReadError("the workbook has no sheets")
    chosen = sheets[0] if sheet is None else next((s for s in sheets if s.name == sheet), None)
    if chosen is None:
        names = ", ".join(repr(info.name) for info in sheets)
        return {"error": f"No sheet named {sheet!r}. Sheets: {names}"}
    formatting = _CellFormatting(_shared_strings(archive), _date_styles(archive), date1904)
    rows, used_range = _sheet_rows(archive, chosen.part, formatting)
    fields = _window(rows, offset, limit, "row")
    content = fields["content"]
    if isinstance(content, str) and content:
        width = max(line.count("\t") for line in content.splitlines())
        header = "\t".join(["row", *(_column_letters(c) for c in range(1, width + 1))])
        fields["content"] = f"{header}\n{content}"
    last_row = rows[-1].index if rows else 0
    sheet_list: list[JsonValue] = [
        {"name": info.name, "hidden": True} if info.hidden else {"name": info.name}
        for info in sheets
    ]
    return {
        "path": str(path),
        "format": "xlsx",
        "sheet": chosen.name,
        "sheets": sheet_list,
        "used_range": used_range,
        **fields,
        "total": len(rows),
        "last_row": last_row,
        "note": _paging_note(
            fields,
            f"{len(rows)} non-empty rows (last row {last_row}) in sheet {chosen.name!r}",
        ),
    }
