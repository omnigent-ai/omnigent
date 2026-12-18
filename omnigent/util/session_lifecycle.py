"""Shared session lifecycle markers and display helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

CLOSED_LABEL_KEY = "omnigent.closed"
CLOSED_LABEL_VALUE = "true"
CLOSED_TITLE_INFIX = ":closed:"


def title_without_closed_marker(title: str | None) -> str | None:
    """
    Remove the legacy internal closed marker from a stored title.

    ``sys_session_close`` historically freed the
    ``(parent_conversation_id, title)`` unique slot by rewriting a
    child title from ``"agent:task"`` to
    ``"agent:task:closed:conv_abc123"``. That suffix is persistence
    metadata, not user-facing text.

    :param title: Stored conversation title, e.g.
        ``"researcher:auth:closed:conv_abc123"``.
    :returns: Title without the closed suffix, e.g.
        ``"researcher:auth"``, or the original value when no marker
        is present.
    """
    if title is None:
        return None
    visible, marker, _suffix = title.partition(CLOSED_TITLE_INFIX)
    return visible if marker else title


@dataclass
class ParsedSessionTitle:
    """
    A child-session title split into its agent + instance components.

    :param agent: The agent/tool segment, e.g. ``"researcher"`` or
        ``"claude-native-ui"``; ``None`` when the title has no colon
        (a top-level/legacy row that isn't a sub-agent).
    :param title: The instance label segment, e.g. ``"auth"`` or
        ``"1"``; ``None`` in the same no-colon case.
    """

    agent: str | None
    title: str | None


def parse_session_title(raw_title: str | None) -> ParsedSessionTitle:
    """
    Split a child-session title into agent + instance label.

    Mirrors the server's ``_child_session_summary_from_conversation``
    parse: the canonical ``"<agent>:<title>"`` form written by
    ``sys_session_send``, plus the 3-segment ``"ui:<agent>:<label>"``
    form written by the Web UI "Add agent" flow. Legacy closed suffixes
    are stripped before parsing so display/tool output stays human
    readable. Returns both fields ``None`` when the title has no colon
    (a top-level conversation that is not a sub-agent).

    :param raw_title: The conversation ``title``, e.g.
        ``"researcher:auth"`` or ``"ui:claude-native-ui:1"``; may be
        ``None``.
    :returns: The parsed agent/title pair.
    """
    display_title = title_without_closed_marker(raw_title)
    if not display_title or ":" not in display_title:
        return ParsedSessionTitle(agent=None, title=None)
    head, _, tail = display_title.partition(":")
    if head == "ui" and ":" in tail:
        agent, _, label = tail.partition(":")
        return ParsedSessionTitle(agent=agent, title=label)
    return ParsedSessionTitle(agent=head, title=tail)


def child_session_label(title: str) -> str:
    """
    Return the label a child session is shown under.

    :param title: Stored child title, e.g. ``"researcher:auth"``, or a plain
        one such as ``"auth"``.
    :returns: The label, e.g. ``"auth"``, without the legacy closed marker.
    """
    return parse_session_title(title).title or title_without_closed_marker(title) or ""


def has_closed_title_marker(title: str | None) -> bool:
    """
    Return whether a stored title carries the legacy closed marker.

    :param title: Stored conversation title, e.g.
        ``"researcher:auth:closed:conv_abc123"``.
    :returns: ``True`` when the title contains
        :data:`CLOSED_TITLE_INFIX`.
    """
    return bool(title and CLOSED_TITLE_INFIX in title)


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
    if has_closed_title_marker(title):
        return title
    suffix = f"{CLOSED_TITLE_INFIX}{session_id}"
    return title[: max(max_chars - len(suffix), 0)] + suffix


def labels_with_closed_status(
    labels: Mapping[str, str] | None,
    title: str | None,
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
    :returns: A mutable labels dict with ``omnigent.closed=true``
        added when the title marker is present.
    """
    result = dict(labels or {})
    if has_closed_title_marker(title):
        result[CLOSED_LABEL_KEY] = CLOSED_LABEL_VALUE
    return result


def is_session_closed(
    labels: Mapping[str, str] | None,
    title: str | None = None,
) -> bool:
    """
    Return whether a session is closed to new user input.

    :param labels: Session labels, e.g.
        ``{"omnigent.closed": "true"}``.
    :param title: Optional stored title for legacy closed rows, e.g.
        ``"researcher:auth:closed:conv_abc123"``.
    :returns: ``True`` when the explicit label is set or the legacy
        title marker is present.
    """
    return (labels or {}).get(CLOSED_LABEL_KEY) == CLOSED_LABEL_VALUE or has_closed_title_marker(
        title
    )
