"""Read PDF pages as extracted text plus a rendered PNG for the agent read tool.

Mirrors Claude Code's ``Read``: short PDFs are returned whole, longer ones
need an explicit page range, and each call is capped so a single read cannot
flood the model's context.
"""

from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path

from omnigent.util.json_types import JsonObject

PDF_WHOLE_DOCUMENT_MAX_PAGES: int = 10
# Same cap as ``content_resolver.MAX_PDF_UPLOAD_BYTES``; not imported to keep the helper light.
MAX_PDF_UPLOAD_BYTES: int = 20 * 1024 * 1024
PDF_MAX_PAGES_PER_READ: int = 20
# Anthropic downscales images past this edge or area, so larger renders only add bytes.
PDF_RENDER_MAX_EDGE_PX: int = 1568
PDF_RENDER_MAX_PIXELS: int = 1_150_000
PDF_PNG_MAX_BYTES: int = 1024 * 1024
# The Claude CLI may echo a tool result twice in one message, and the SDK rejects
# messages over 10 MiB, so keep one copy well under half of that.
PDF_MAX_RESULT_BYTES_PER_READ: int = 4 * 1024 * 1024
# Checked between pages: a single page stuck inside pdfium is not interrupted.
PDF_READ_TIMEOUT_SECONDS: float = 30.0
_JPEG_QUALITY = 80

_PDF_MAGIC = b"%PDF-"


def is_pdf_file(path: Path) -> bool:
    """Return whether *path* starts with the ``%PDF-`` header."""
    with path.open("rb") as handle:
        return handle.read(len(_PDF_MAGIC)) == _PDF_MAGIC


def parse_page_range(spec: str, total_pages: int) -> list[int]:
    """Parse a 1-indexed inclusive range such as ``"3"`` or ``"1-5"`` into page numbers.

    :raises ValueError: For malformed, out-of-bounds or oversized ranges.
    """
    first_text, dash, last_text = spec.strip().partition("-")
    try:
        first = int(first_text)
        last = int(last_text) if dash else first
    except ValueError:
        raise ValueError(f'Invalid pages {spec!r}; use e.g. "3" or "1-5".') from None
    if first < 1 or last < first or last > total_pages:
        raise ValueError(f"Invalid pages {spec!r}; this PDF has {total_pages} pages.")
    if last - first + 1 > PDF_MAX_PAGES_PER_READ:
        raise ValueError(f"Invalid pages {spec!r}; at most {PDF_MAX_PAGES_PER_READ} per call.")
    return list(range(first, last + 1))


def read_pdf_pages(path: Path, pages: str | None) -> JsonObject:
    """Extract text and render an image for each requested page of a PDF.

    :param pages: Page range, or ``None`` for the whole (short) document.
    :returns: ``{"path", "total_pages", "pages": [{"page", "text",
        "media_type", "image_base64"}]}``, or ``{"error"}`` (with ``total_pages`` once known).
    """
    size = path.stat().st_size
    if size > MAX_PDF_UPLOAD_BYTES:
        return {"error": f"PDF too large ({size} bytes; limit {MAX_PDF_UPLOAD_BYTES})."}
    # Lazy: the helper runtime must start even when the optional wheel is missing.
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return {"error": "PDF reading requires `pip install 'omnigent[pdf]'`."}

    try:
        document = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as exc:
        return {"error": f"Could not open PDF: {exc}"}
    try:
        total_pages = len(document)
        if pages is None:
            if total_pages > PDF_WHOLE_DOCUMENT_MAX_PAGES:
                return {
                    "error": (
                        f"This PDF has {total_pages} pages. Pass pages (e.g. "
                        f'"1-5"); at most {PDF_MAX_PAGES_PER_READ} pages per call.'
                    ),
                    "total_pages": total_pages,
                }
            selected = list(range(1, total_pages + 1))
        else:
            try:
                selected = parse_page_range(pages, total_pages)
            except ValueError as exc:
                return {"error": str(exc), "total_pages": total_pages}
        rendered: list[JsonObject] = []
        result_bytes = 0
        deadline = time.monotonic() + PDF_READ_TIMEOUT_SECONDS
        for number in selected:
            if time.monotonic() > deadline:
                return {
                    "error": (
                        f"PDF read exceeded {PDF_READ_TIMEOUT_SECONDS:g}s; "
                        "pass a smaller pages range."
                    ),
                    "total_pages": total_pages,
                }
            page = {"page": number, **_render_page(document[number - 1])}
            # JSON-escaped text can be several times its length; budget it like the images.
            result_bytes += len(str(page["image_base64"])) + len(json.dumps(page["text"]))
            if result_bytes > PDF_MAX_RESULT_BYTES_PER_READ:
                limit = f"{PDF_MAX_RESULT_BYTES_PER_READ} byte result limit"
                error = (
                    f"Page {number} alone exceeds the {limit}."
                    if not rendered
                    else f"Pages {selected[0]}-{number} exceed the {limit}; about "
                    f"{len(rendered)} of these pages fit in one read. Pass a smaller pages range."
                )
                return {"error": error, "total_pages": total_pages}
            rendered.append(page)
    except pdfium.PdfiumError as exc:
        return {"error": f"Could not read PDF: {exc}"}
    finally:
        document.close()
    return {"path": str(path), "total_pages": total_pages, "pages": rendered}


def _render_page(page: object) -> JsonObject:
    """Return one page's text and base64 PNG (JPEG when large), closing the page."""
    import pypdfium2 as pdfium

    assert isinstance(page, pdfium.PdfPage)
    try:
        text_page = page.get_textpage()
        try:
            text = text_page.get_text_range().strip()
        finally:
            text_page.close()
        width, height = page.get_size()
        scale = min(
            PDF_RENDER_MAX_EDGE_PX / max(width, height),
            (PDF_RENDER_MAX_PIXELS / (width * height)) ** 0.5,
        )
        image = page.render(scale=scale).to_pil()
    finally:
        page.close()
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    media_type = "image/png"
    if buffer.tell() > PDF_PNG_MAX_BYTES:
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=_JPEG_QUALITY)
        media_type = "image/jpeg"
    return {
        "text": text,
        "media_type": media_type,
        "image_base64": base64.b64encode(buffer.getvalue()).decode("ascii"),
    }
