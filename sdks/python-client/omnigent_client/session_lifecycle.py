"""Session lifecycle markers and display helpers.

Stdlib-only, so the client and the UI SDK can tell a closed session without
the ``omnigent`` server package; :mod:`omnigent.util.session_lifecycle`
re-exports these names for server code.
"""

from __future__ import annotations

from collections.abc import Mapping

CLOSED_LABEL_KEY = "omnigent.closed"
CLOSED_LABEL_VALUE = "true"
CLOSED_TITLE_INFIX = ":closed:"

# Hex length of a bare uuid4 id. Accept the same spellings the server stores
# and clients still paste: bare hex, dashed, and a legacy ``conv_<hex>`` (or
# other known) prefix — so a tombstone written before the id migration still
# matches the row.
_UUID_HEX_LEN = 32
_LEGACY_ID_PREFIXES = frozenset(
    {
        "ag",
        "conv",
        "host",
        "pol",
        "file",
        "cmt",
        "msg",
        "fc",
        "fco",
        "err",
        "rs",
        "cmp",
        "nt",
        "rse",
        "sc",
        "tc",
        "rd",
        "agy_conv",
    }
)


def _uuid_bytes(value: str) -> bytes | None:
    """16 raw bytes for a supported UUID spelling, or ``None`` if not one."""
    normalized = value.replace("-", "")
    if "_" in normalized:
        prefix, _, tail = normalized.rpartition("_")
        if prefix in _LEGACY_ID_PREFIXES and len(tail) == _UUID_HEX_LEN:
            normalized = tail
    if len(normalized) != _UUID_HEX_LEN:
        return None
    try:
        return bytes.fromhex(normalized)
    except ValueError:
        return None


def _same_id(left: str, right: str) -> bool:
    """Whether two id spellings (bare, dashed, ``conv_``-prefixed, any case) name one row."""
    if left == right:
        return True
    left_bytes = _uuid_bytes(left)
    right_bytes = _uuid_bytes(right)
    return left_bytes is not None and left_bytes == right_bytes


def _closed_marker_start(title: str | None, conversation_id: str | None) -> int | None:
    """
    Where the row's own closed suffix starts in *title*, or ``None`` without one.

    The suffix is ``":closed:"`` followed by this row's id in any spelling it has
    been written with, e.g. ``conv_<hex>`` before the id migration. Any other text
    after ``":closed:"`` is user text.
    """
    if not title or not conversation_id:
        return None
    start = title.rfind(CLOSED_TITLE_INFIX)
    if start < 0:
        return None
    return start if _same_id(title[start + len(CLOSED_TITLE_INFIX) :], conversation_id) else None


def title_without_closed_marker(title: str | None, *, conversation_id: str | None) -> str | None:
    """
    Remove the legacy internal closed marker from a stored title.

    ``sys_session_close`` historically freed the
    ``(parent_conversation_id, title)`` unique slot by rewriting a
    child title from ``"agent:task"`` to
    ``"agent:task:closed:conv_abc123"``. That suffix is persistence
    metadata, not user-facing text.

    :param title: Stored conversation title, e.g.
        ``"researcher:auth:closed:conv_abc123"``.
    :param conversation_id: The row's own id, which the marker ends with. A
        title is only treated as marked when it carries that exact suffix, so a
        user-chosen title containing ``":closed:"`` is left alone. Pass ``None``
        when the row's id is unknown; the title is then returned unchanged.
    :returns: Title without the closed suffix, e.g.
        ``"researcher:auth"``, or the original value when no marker
        is present.
    """
    start = _closed_marker_start(title, conversation_id)
    return title if start is None or title is None else title[:start]


def has_closed_title_marker(title: str | None, *, conversation_id: str | None) -> bool:
    """
    Return whether a stored title carries the legacy closed marker.

    :param title: Stored conversation title, e.g.
        ``"researcher:auth:closed:conv_abc123"``.
    :param conversation_id: The row's own id, which the marker ends with.
        An unknown (``None``) id never matches.
    :returns: ``True`` when the title ends with this row's closed suffix.
    """
    return _closed_marker_start(title, conversation_id) is not None


def labels_with_closed_status(
    labels: Mapping[str, str] | None,
    title: str | None,
    *,
    conversation_id: str | None,
) -> dict[str, str]:
    """
    Return labels augmented with the derived closed-state marker.

    New closes persist ``omnigent.closed=true`` directly. Older
    rows only have the title suffix, so API responses synthesize the
    same label for clients and write guards.

    :param labels: Persisted session labels, e.g.
        ``{"omnigent.wrapper": "codex-native-ui"}``.
    :param title: Stored conversation title, e.g.
        ``"researcher:auth:closed:conv_abc123"``.
    :param conversation_id: The row's own id, which the marker ends with.
    :returns: A mutable labels dict with ``omnigent.closed=true``
        added when the title marker is present.
    """
    result = dict(labels or {})
    if has_closed_title_marker(title, conversation_id=conversation_id):
        result[CLOSED_LABEL_KEY] = CLOSED_LABEL_VALUE
    return result


def is_session_closed(
    labels: Mapping[str, str] | None,
    title: str | None = None,
    *,
    conversation_id: str | None,
) -> bool:
    """
    Return whether a session is closed to new user input.

    :param labels: Session labels, e.g.
        ``{"omnigent.closed": "true"}``.
    :param title: Optional stored title for legacy closed rows, e.g.
        ``"researcher:auth:closed:conv_abc123"``.
    :param conversation_id: The row's own id, which the legacy marker ends
        with. With ``None`` only the label is consulted, so a title is never
        mistaken for internal state.
    :returns: ``True`` when the explicit label is set or the legacy
        title marker is present.
    """
    return (labels or {}).get(CLOSED_LABEL_KEY) == CLOSED_LABEL_VALUE or has_closed_title_marker(
        title, conversation_id=conversation_id
    )
