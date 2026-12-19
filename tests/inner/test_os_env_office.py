"""Bounded text reads of .docx, .xlsx and .pptx files for ``sys_os_read``."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

import omnigent.inner.os_env_office as office
from omnigent.inner.os_env_office import read_document

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_S_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def write_archive(path: Path, parts: dict[str, str]) -> Path:
    """Write *parts* (archive name to XML) as a zip at *path*."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, xml in parts.items():
            archive.writestr(name, xml)
    return path


def _rels(*relationships: tuple[str, str, str]) -> str:
    entries = "".join(
        f'<Relationship Id="{rel_id}" Type="{_REL_TYPE}/{kind}" Target="{target}"/>'
        for rel_id, kind, target in relationships
    )
    return f'<Relationships xmlns="{_PKG_NS}">{entries}</Relationships>'


# ── Word ──────────────────────────────────────────────────────


def word_paragraph(text: str, style: str | None = None, *, listed: bool = False) -> str:
    """:returns: A ``w:p`` element with *text*, an optional style and list marker."""
    properties = ""
    if style or listed:
        style_xml = f'<w:pStyle w:val="{style}"/>' if style else ""
        list_xml = '<w:numPr><w:numId w:val="1"/></w:numPr>' if listed else ""
        properties = f"<w:pPr>{style_xml}{list_xml}</w:pPr>"
    return f"<w:p>{properties}<w:r><w:t>{text}</w:t></w:r></w:p>"


def write_docx(path: Path, body: str) -> Path:
    """Write a .docx whose body is *body*, with a heading style and an outline-level style."""
    styles = (
        f'<w:styles xmlns:w="{_W_NS}">'
        '<w:style w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>'
        '<w:style w:styleId="Berschrift2"><w:name w:val="Custom"/>'
        '<w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
        "</w:styles>"
    )
    document = f'<w:document xmlns:w="{_W_NS}"><w:body>{body}</w:body></w:document>'
    return write_archive(path, {"word/document.xml": document, "word/styles.xml": styles})


def test_docx_reads_headings_lists_and_tables_in_order(tmp_path: Path) -> None:
    body = (
        word_paragraph("Quarterly report", "Heading1")
        + word_paragraph("Revenue grew.")
        + word_paragraph("")
        + word_paragraph("Regional detail", "Berschrift2")
        + word_paragraph("North up", listed=True)
        + "<w:tbl><w:tr><w:tc>"
        + word_paragraph("Region")
        + "</w:tc><w:tc>"
        + word_paragraph("Sales")
        + "</w:tc></w:tr><w:tr><w:tc>"
        + word_paragraph("North")
        + "</w:tc><w:tc>"
        + word_paragraph("12")
        + "</w:tc></w:tr></w:tbl>"
        + "<w:sdt><w:sdtContent>"
        + word_paragraph("Inside a content control")
        + "</w:sdtContent></w:sdt>"
    )
    path = write_docx(tmp_path / "report.docx", body)

    result = read_document(path, "docx", offset=1, limit=None)

    assert result["content"] == (
        "# Quarterly report\n"
        "Revenue grew.\n"
        "## Regional detail\n"
        "- North up\n"
        "| Region | Sales |\n"
        "| North | 12 |\n"
        "Inside a content control"
    )
    assert result["total"] == 7
    assert result["headings"] == [
        {"paragraph": 1, "level": 1, "text": "Quarterly report"},
        {"paragraph": 3, "level": 2, "text": "Regional detail"},
    ]
    assert result["truncated"] is False
    assert "next_offset" not in result


def test_docx_window_reports_where_to_continue(tmp_path: Path) -> None:
    paragraphs = "".join(word_paragraph(f"line {n}") for n in range(1, 11))
    path = write_docx(tmp_path / "notes.docx", paragraphs)

    result = read_document(path, "docx", offset=4, limit=3)

    assert result["content"] == "line 4\nline 5\nline 6"
    assert (result["offset"], result["returned"], result["total"]) == (4, 3, 10)
    assert result["next_offset"] == 7
    assert result["truncated"] is False
    assert "offset=7" in str(result["note"])


def test_document_text_is_cut_at_the_character_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(office, "MAX_DOCUMENT_CHARS", 25)
    path = write_docx(
        tmp_path / "long.docx",
        word_paragraph("a" * 10)
        + word_paragraph("b" * 10)
        + word_paragraph("c" * 10)
        + word_paragraph("d" * 60),
    )

    first = read_document(path, "docx", offset=1, limit=None)
    oversized = read_document(path, "docx", offset=4, limit=None)

    assert first["content"] == "a" * 10 + "\n" + "b" * 10
    assert first["truncated"] is True
    assert first["next_offset"] == 3
    assert "read size limit" in str(first["note"])
    # A single paragraph over the budget is cut rather than returning nothing.
    assert str(oversized["content"]).startswith("d" * 25 + "\n[... cut")
    assert oversized["returned"] == 1
    assert oversized["truncated"] is True


# ── Excel ─────────────────────────────────────────────────────


def write_xlsx(path: Path, sheets: dict[str, str], *, date1904: bool = False) -> Path:
    """Write an .xlsx with one worksheet per entry of *sheets* (name to row XML).

    Sheets whose name starts with ``hidden`` are hidden. Cell style 1 is the
    built-in date format, 2 a custom date-time format, 3 a non-date custom format.
    """
    names = list(sheets)
    workbook_sheets = "".join(
        f'<sheet name="{name}" sheetId="{n}" r:id="rId{n}"'
        + (' state="hidden"' if name.startswith("hidden") else "")
        + "/>"
        for n, name in enumerate(names, start=1)
    )
    workbook_pr = '<workbookPr date1904="1"/>' if date1904 else ""
    parts = {
        "xl/workbook.xml": (
            f'<workbook xmlns="{_S_NS}" xmlns:r="{_R_NS}">{workbook_pr}'
            f"<sheets>{workbook_sheets}</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": _rels(
            *(
                (f"rId{n}", "worksheet", f"worksheets/sheet{n}.xml")
                for n in range(1, len(names) + 1)
            )
        ),
        "xl/sharedStrings.xml": (
            f'<sst xmlns="{_S_NS}"><si><t>Name</t></si>'
            "<si><r><t>Rich </t></r><r><t>text</t></r></si></sst>"
        ),
        "xl/styles.xml": (
            f'<styleSheet xmlns="{_S_NS}">'
            '<numFmts><numFmt numFmtId="164" formatCode="yyyy-mm-dd hh:mm"/>'
            '<numFmt numFmtId="165" formatCode="&quot;day&quot; 0.00"/></numFmts>'
            '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/>'
            '<xf numFmtId="165"/></cellXfs></styleSheet>'
        ),
    }
    for n, rows in enumerate(sheets.values(), start=1):
        parts[f"xl/worksheets/sheet{n}.xml"] = (
            f'<worksheet xmlns="{_S_NS}"><dimension ref="A1:D9"/>'
            f"<sheetData>{rows}</sheetData></worksheet>"
        )
    return write_archive(path, parts)


_DATA_ROWS = (
    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c></row>'
    '<row r="2"><c r="A2"><v>42</v></c><c r="B2"><v>2.5</v></c>'
    '<c r="C2" t="b"><v>1</v></c><c r="D2" t="inlineStr"><is><t>inline</t></is></c></row>'
    '<row r="5"><c r="A5" s="1"><v>45658</v></c><c r="B5" s="2"><v>45658.5</v></c>'
    '<c r="C5" s="3"><v>7</v></c><c r="D5" t="e"><v>#DIV/0!</v></c></row>'
    '<row r="9"><c r="B9" t="str"><v>formula text</v></c></row>'
)


def test_xlsx_reads_cells_with_types_dates_and_column_gaps(tmp_path: Path) -> None:
    path = write_xlsx(tmp_path / "data.xlsx", {"Data": _DATA_ROWS, "hidden notes": ""})

    result = read_document(path, "xlsx", offset=1, limit=None)

    assert str(result["content"]).splitlines() == [
        "row\tA\tB\tC\tD",
        "1\tName\t\tRich text",
        "2\t42\t2.5\tTRUE\tinline",
        "5\t2025-01-01\t2025-01-01 12:00:00\t7\t#DIV/0!",
        "9\t\tformula text",
    ]
    assert result["sheet"] == "Data"
    assert result["sheets"] == [{"name": "Data"}, {"name": "hidden notes", "hidden": True}]
    assert result["used_range"] == "A1:D9"
    assert (result["total"], result["last_row"]) == (4, 9)


def test_xlsx_offset_counts_sheet_row_numbers(tmp_path: Path) -> None:
    path = write_xlsx(tmp_path / "data.xlsx", {"Data": _DATA_ROWS})

    result = read_document(path, "xlsx", offset=2, limit=3)

    assert str(result["content"]).splitlines()[1:] == ["2\t42\t2.5\tTRUE\tinline"]
    assert result["next_offset"] == 5
    assert result["truncated"] is False


def test_xlsx_sheet_selection_and_1904_dates(tmp_path: Path) -> None:
    rows = '<row r="1"><c r="A1" s="1"><v>0</v></c></row>'
    path = write_xlsx(tmp_path / "book.xlsx", {"First": "", "Second": rows}, date1904=True)

    chosen = read_document(path, "xlsx", offset=1, limit=None, sheet="Second")
    missing = read_document(path, "xlsx", offset=1, limit=None, sheet="Third")

    assert str(chosen["content"]).splitlines() == ["row\tA", "1\t1904-01-01"]
    assert missing == {"error": "No sheet named 'Third'. Sheets: 'First', 'Second'"}


# ── PowerPoint ────────────────────────────────────────────────


def pptx_slide(*texts: str, hidden: bool = False) -> str:
    """:returns: Slide XML with one text paragraph per entry of *texts*."""
    paragraphs = "".join(f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>" for text in texts)
    show = ' show="0"' if hidden else ""
    return (
        f'<p:sld xmlns:p="{_P_NS}" xmlns:a="{_A_NS}"{show}><p:cSld><p:spTree>'
        f"<p:sp><p:txBody>{paragraphs}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )


def write_pptx(path: Path, slides: list[str], notes: dict[int, str] | None = None) -> Path:
    """Write a .pptx of *slides*, with speaker *notes* keyed by slide position.

    Slide files are numbered in reverse so a reader must follow the deck order.
    """
    count = len(slides)
    parts = {
        "ppt/presentation.xml": (
            f'<p:presentation xmlns:p="{_P_NS}" xmlns:r="{_R_NS}"><p:sldIdLst>'
            + "".join(f'<p:sldId id="{255 + n}" r:id="rId{n}"/>' for n in range(1, count + 1))
            + "</p:sldIdLst></p:presentation>"
        ),
        "ppt/_rels/presentation.xml.rels": _rels(
            *(
                (f"rId{n}", "slide", f"slides/slide{count + 1 - n}.xml")
                for n in range(1, count + 1)
            )
        ),
    }
    for position, slide in enumerate(slides, start=1):
        parts[f"ppt/slides/slide{count + 1 - position}.xml"] = slide
    for position, text in (notes or {}).items():
        file_number = count + 1 - position
        parts[f"ppt/slides/_rels/slide{file_number}.xml.rels"] = _rels(
            ("rId1", "notesSlide", f"../notesSlides/notesSlide{file_number}.xml")
        )
        parts[f"ppt/notesSlides/notesSlide{file_number}.xml"] = (
            f'<p:notes xmlns:p="{_P_NS}" xmlns:a="{_A_NS}"><p:cSld><p:spTree>'
            '<p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>'
            "<p:txBody><a:p><a:r><a:t>99</a:t></a:r></a:p></p:txBody></p:sp>"
            '<p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
            f"<p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>"
            "</p:spTree></p:cSld></p:notes>"
        )
    return write_archive(path, parts)


def test_pptx_reads_slides_in_deck_order_with_notes(tmp_path: Path) -> None:
    path = write_pptx(
        tmp_path / "deck.pptx",
        [pptx_slide("Welcome", "Agenda"), pptx_slide(), pptx_slide("Backup", hidden=True)],
        notes={1: "Say hello"},
    )

    result = read_document(path, "pptx", offset=1, limit=None)

    assert result["content"] == (
        "--- slide 1 of 3 ---\nWelcome\nAgenda\nNotes:\nSay hello\n"
        "--- slide 2 of 3 ---\n(no text)\n"
        "--- slide 3 of 3 (hidden) ---\nBackup"
    )
    assert result["total"] == 3


def test_pptx_window_reads_only_the_requested_slides(tmp_path: Path) -> None:
    path = write_pptx(tmp_path / "deck.pptx", [pptx_slide(f"Slide {n}") for n in range(1, 6)])

    result = read_document(path, "pptx", offset=2, limit=2)

    assert result["content"] == "--- slide 2 of 5 ---\nSlide 2\n--- slide 3 of 5 ---\nSlide 3"
    assert result["next_offset"] == 4


# ── Untrusted archives ────────────────────────────────────────


def test_non_archive_document_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "locked.docx"
    # Password-protected Office files are OLE compound files, not zip archives.
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64)

    result = read_document(path, "docx", offset=1, limit=None)

    assert "not an Office Open XML archive" in str(result["error"])


def test_oversized_part_fails_instead_of_inflating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(office, "MAX_PART_BYTES", 1024)
    path = write_docx(tmp_path / "bomb.docx", word_paragraph("x" * 50_000))

    result = read_document(path, "docx", offset=1, limit=None)

    assert "is larger than 1024 bytes" in str(result["error"])


@pytest.mark.parametrize(
    ("parts", "message"),
    [
        ({"word/document.xml": "<w:document"}, "Could not read"),
        ({"other.xml": "<x/>"}, "missing part word/document.xml"),
    ],
)
def test_malformed_archive_is_an_error(
    tmp_path: Path, parts: dict[str, str], message: str
) -> None:
    path = write_archive(tmp_path / "broken.docx", parts)

    result = read_document(path, "docx", offset=1, limit=None)

    assert message in str(result["error"])


def test_sheet_is_rejected_for_other_documents(tmp_path: Path) -> None:
    path = write_docx(tmp_path / "report.docx", word_paragraph("text"))

    assert read_document(path, "docx", offset=1, limit=None, sheet="Data") == {
        "error": "sheet applies only to .xlsx files"
    }
