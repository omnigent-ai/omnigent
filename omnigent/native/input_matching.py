"""Pure text and attachment matching for native input receipts."""

from __future__ import annotations

import re
from typing import Any

from omnigent.inner.native_attachments import ATTACHMENT_MARKER_STRIP_PATTERN

# Strip one leading generated marker per queued file block, leaving a person's text intact.
_ONE_LEADING_ATTACHMENT_MARKER_RE = re.compile(rf"^\s*(?:{ATTACHMENT_MARKER_STRIP_PATTERN})\s*")
_ATTACHMENT_BLOCK_TYPES = frozenset({"input_image", "input_file"})


def _content_text(content: list[dict[str, Any]]) -> str:
    """Extract text blocks from a pending-input content list."""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type in {"input_text", "text", "output_text"}:
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _collapse_whitespace(text: str) -> str:
    """Collapse whitespace runs so paste and mirror spacing differences cancel out."""
    return " ".join(text.split())


def _attachment_count(content: list[dict[str, Any]]) -> int:
    """Number of file blocks in queued content — one generated marker line each."""
    return sum(
        1
        for block in content
        if isinstance(block, dict) and block.get("type") in _ATTACHMENT_BLOCK_TYPES
    )


def _strip_generated_markers(text: str, count: int) -> str:
    """
    Drop up to ``count`` generated attachment marker lines from the front of a mirror.

    Stops early when the text has fewer leading marker lines, so nothing but
    the executor's own prefix is ever removed.

    :param text: Mirrored transcript text, e.g.
        ``"[Attached: /tmp/x.png]\\n\\nlook at this"``.
    :param count: File blocks on the queued message the mirror is compared to.
    :returns: The text behind the generated markers, e.g. ``"look at this"``.
    """
    for _ in range(count):
        stripped, removed = _ONE_LEADING_ATTACHMENT_MARKER_RE.subn("", text, count=1)
        if not removed:
            break
        text = stripped
    return text
