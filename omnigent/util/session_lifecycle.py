"""Shared session lifecycle markers and display helpers."""

from __future__ import annotations

from collections.abc import Mapping

from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

CLOSED_LABEL_KEY = "omnigent.closed"
CLOSED_LABEL_VALUE = "true"
CLOSED_TITLE_INFIX = ":closed:"


def _same_id(left: str, right: str) -> bool:
    """Whether two id spellings (bare, dashed, ``conv_``-prefixed, any case) name one row."""
    if left == right:
        return True
    try:
        return uuid_to_bytes(left) == uuid_to_bytes(right)
    except InvalidUuidError:
        return False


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


def closed_title(title: str, session_id: str, max_chars: int) -> str:
    """
    Return the stored title that frees a sub-agent's ``(parent, title)`` slot.

    Appends the closed marker and the session's id, trimming the visible part
    so the result fits *max_chars*. A title that already carries the marker
    is returned unchanged.

    :param title: Visible sub-agent title, e.g. ``"researcher:auth"``.
    :param session_id: The closed session's id, e.g. ``"conv_abc123"``.
    :param max_chars: Longest stored title the server accepts, e.g. ``200``.
    :returns: e.g. ``"researcher:auth:closed:conv_abc123"``.
    """
    if has_closed_title_marker(title, conversation_id=session_id):
        return title
    suffix = f"{CLOSED_TITLE_INFIX}{session_id}"
    return title[: max(max_chars - len(suffix), 0)] + suffix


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


# How a provider retry starts its ``blocked_on`` label (``_post_retry_status`` in
# the OpenCode forwarder): the turn is still working, and no person is asked anything.
PROVIDER_RETRY_BLOCKED_ON_PREFIX = "Retrying"


def blocked_on_asks_person(blocked_on: object) -> bool:
    """
    Return whether a session's ``blocked_on`` reason asks a person something.

    A native runner reports why an agent is parked on a terminal prompt as
    ``blocked_on``. A provider retry also sets ``blocked_on`` while its turn
    works on, so it doesn't count.

    :param blocked_on: The reason, e.g. ``"permission prompt"``, or ``None``.
    :returns: ``True`` when the reason means a person is asked something.
    """
    if not isinstance(blocked_on, str) or not blocked_on:
        return False
    return not blocked_on.startswith(PROVIDER_RETRY_BLOCKED_ON_PREFIX)
