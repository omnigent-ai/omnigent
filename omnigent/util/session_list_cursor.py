"""Shared recognition of private session-list positions."""

from __future__ import annotations

import hashlib
import secrets
import uuid

SESSION_LIST_CURSOR_SLOTS = 64


def is_private_session_list_cursor(token: str) -> bool:
    """Recognize an opaque position independently of its evictable slot."""
    try:
        token = uuid.UUID(token).hex
    except (ValueError, AttributeError):
        return False
    # Raw ids match this 48-bit check with negligible probability. A forged
    # match only causes a harmless cursor-free restart, never access to a position.
    return int(token[:2], 16) < SESSION_LIST_CURSOR_SLOTS and secrets.compare_digest(
        token[20:], hashlib.sha256(token[:20].encode()).hexdigest()[:12]
    )
