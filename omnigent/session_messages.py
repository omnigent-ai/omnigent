"""Helpers for identifying messages sent by another session."""

from __future__ import annotations

import re

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_PEER_MESSAGE_HEADER_RE = re.compile(
    r"\[Message from session ([A-Za-z0-9_-]{1,128})(?:[ \t]+[^\]\r\n]*)?\]\Z"
)


def safe_session_id(value: object) -> str | None:
    """Return a bounded session id made from safe header characters."""
    return value if isinstance(value, str) and _SESSION_ID_RE.fullmatch(value) else None


def source_session_id_from_content(content: object) -> str | None:
    """Read only the peer id in a content block's leading message header."""
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        first_line = text.splitlines()[0] if text else ""
        match = _PEER_MESSAGE_HEADER_RE.fullmatch(first_line)
        return safe_session_id(match.group(1)) if match else None
    return None
