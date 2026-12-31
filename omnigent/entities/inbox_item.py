"""Inbox item entity: one suggestion an agent posted to its owner's Inbox."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass
class InboxItem:
    """A suggestion an agent posted to a user's Inbox.

    :param id: Hex UUID of the item, e.g. ``"3f2a..."``.
    :param user_id: Owner of the item, e.g. ``"alice@example.com"``, or the
        reserved ``"local"`` user in single-user mode.
    :param source_session_id: Session whose agent posted the item,
        e.g. ``"conv_abc123"``.
    :param agent_id: Agent of that session.
    :param kind: ``"followup"``, ``"info"``, or ``"reminder"``.
    :param title: One-line summary shown on the collapsed card.
    :param body_md: Markdown body.
    :param links: Evidence links, each ``{"type": "session" | "pr" | "url",
        "ref": ..., "label": ...}``; the first is the primary link.
    :param actions: Agent-defined actions, each ``{"label": ..., "prompt": ...}``
        plus an optional ``"target"`` (``"new_session"`` or ``"source_session"``).
        Without a target, or with ``"new_session"``, choosing one opens a new
        session prefilled with its prompt; ``"source_session"`` sends the prompt
        to the posting session as the user's message.
    :param media: Typed rich-content blocks drawn on the card, such as
        ``{"type": "chart", "chart": {...}}``; see :mod:`omnigent.server.inbox_media`.
    :param primary_link: Canonical form of the first link, or ``None``.
    :param topic: The agent's short slug for what the item is about,
        e.g. ``"rampup-flag"``.
    :param dedupe_key: Versioned duplicate-detection key; see
        :mod:`omnigent.server.inbox_dedupe`.
    :param status: ``"unread"``, ``"read"``, ``"snoozed"``, ``"done"``, or ``"dismissed"``.
    :param resolution: How the item was closed: ``"none"`` while open;
        ``"action_taken"`` or ``"already_done"``, which make the status
        ``"done"``; or a Dismiss reason (``"useful"``, ``"not_relevant"``,
        ``"incorrect"``, ``"not_now"``), which makes it ``"dismissed"``. ``"withdrawn"`` also
        dismisses the item, but comes from its posting session, not the owner.
    :param feedback_text: The user's comment, or ``None``.
    :param created_at: Unix epoch seconds when the item was posted, or, if later, when a
        snooze or the post's ``show_at`` makes it appear.
    :param resolved_at: When last resolved or withdrawn, in Unix epoch seconds, or ``None``.
    :param expires_at: Unix epoch seconds after which a new post with the
        same key creates a fresh item, or ``None`` for never.
    :param resolution_action: Index into ``actions`` of the action taken, or ``None``.
    """

    id: str
    user_id: str
    source_session_id: str
    agent_id: str
    kind: str
    title: str
    body_md: str
    links: list[dict[str, Any]]
    actions: list[dict[str, str]]
    media: list[dict[str, Any]]
    primary_link: str | None
    topic: str
    dedupe_key: str
    status: str
    resolution: str
    feedback_text: str | None
    created_at: int
    resolved_at: int | None = None
    expires_at: int | None = None
    resolution_action: int | None = None
