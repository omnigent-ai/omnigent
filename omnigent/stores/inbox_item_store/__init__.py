"""Inbox item store: suggestions agents post to their owner's Inbox."""

from __future__ import annotations

import dataclasses
from abc import ABC, abstractmethod
from typing import Any

from omnigent.entities import InboxItem

# Maximum open items and maximum posts in a rolling 24 hours, per session.
INBOX_ITEMS_PER_SESSION = 10
# Starts the duplicate key of a card the server posts itself, such as an owner notice
# credited to the Lead. The session's cap never refuses one, though it counts toward it;
# its one-key-per-topic duplicate rule keeps it from flooding.
SERVER_CARD_KEY_PREFIX = "server:"


def is_server_card_key(dedupe_key: str) -> bool:
    """Whether *dedupe_key* marks a card the server posted, not the session's agent."""
    return dedupe_key.startswith(SERVER_CARD_KEY_PREFIX)


class DuplicateInboxItemError(Exception):
    """Raised when an insert collides with an existing item's duplicate key."""


class InboxSessionCapError(Exception):
    """The session has too many open items, or must wait before posting again."""

    def __init__(self, source_session_id: str, *, retry_after_s: int | None = None) -> None:
        super().__init__(source_session_id)
        self.retry_after_s = retry_after_s


class InboxItemTooLargeError(Exception):
    """Raised when a text field exceeds the stored-size limit after compression."""


@dataclasses.dataclass(frozen=True)
class NewInboxItem:
    """Fields for an item to insert; the store assigns ``id`` and timestamps.

    :param user_id: Owner of the item.
    :param source_session_id: Session whose agent posted it.
    :param agent_id: Agent of that session.
    :param kind: ``"followup"``, ``"info"``, or ``"reminder"``.
    :param title: One-line summary.
    :param body_md: Markdown body.
    :param links: Evidence links; the first is the primary link.
    :param actions: Agent-defined actions, each ``{"label": ..., "prompt": ...}``
        plus an optional ``"target"``.
    :param media: Validated rich-content blocks, possibly empty.
    :param primary_link: Canonical form of the first link, or ``None``.
    :param topic: Normalized topic slug.
    :param dedupe_key: Versioned duplicate-detection key.
    :param expires_at: Unix epoch seconds after which the key may be reused.
    :param show_at: Unix epoch seconds until which the item starts out snoozed.
    """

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
    expires_at: int | None = None
    show_at: int | None = None


@dataclasses.dataclass(frozen=True)
class MarkReadBatch:
    """One bounded batch's outcome: the ids it changed, the cursor for the
    next batch, and — on a walk that starts at the newest — the newest
    scanned row's key, which the caller bounds its top-up walk with."""

    ids: list[str]
    next_cursor: tuple[int, str] | None
    first_cursor: tuple[int, str] | None


@dataclasses.dataclass(frozen=True)
class InboxItemCreateResult:
    """Created item and whether its transaction retired an existing key holder."""

    item: InboxItem
    replaced_expired: bool


class InboxItemStore(ABC):
    """Abstract base for Inbox item persistence. Every method is scoped to one owner."""

    def __init__(self, storage_location: str) -> None:
        """Initialize the store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///chat.db"`` for SQLAlchemy.
        """
        self.storage_location = storage_location

    @abstractmethod
    def get(self, item_id: str, user_id: str) -> InboxItem | None:
        """Return the owner's item, or ``None`` if missing or owned by someone else.

        :param item_id: Hex UUID of the item.
        :param user_id: The owner the item must belong to.
        """

    @abstractmethod
    def get_by_dedupe_key(self, user_id: str, dedupe_key: str) -> InboxItem | None:
        """Return the owner's item holding *dedupe_key*, or ``None``.

        :param user_id: The owner to search.
        :param dedupe_key: A versioned key, e.g. ``"v1:3f2a..."``.
        """

    def create(self, item: NewInboxItem, *, retire_item_id: str | None = None) -> InboxItem:
        """Insert *item* as an unread item, in one transaction with its admission checks.

        Each session may hold :data:`INBOX_ITEMS_PER_SESSION` open items and post
        that many in 24 hours. A server card counts but is never refused. The counts
        and the insert share one write transaction, which serializes them on
        SQLite; on databases with concurrent writers, posts racing for the last
        place can each commit, so the cap is a bound, not an exact limit.

        :param item: The item's fields.
        :param retire_item_id: An expired or withdrawn item holding the same key; its key is
            rewritten to ``"<key>#<its id>"`` in the same transaction so the
            unique index accepts the new item.
        :returns: The created item.
        :raises DuplicateInboxItemError: If another item already holds the key.
        :raises InboxSessionCapError: If either session limit has been reached.
        :raises InboxItemTooLargeError: If a text field is too large to store.
        """
        return self.create_with_result(item, retire_item_id=retire_item_id).item

    @abstractmethod
    def create_with_result(
        self, item: NewInboxItem, *, retire_item_id: str | None = None
    ) -> InboxItemCreateResult:
        """Like :meth:`create`, also returning the committed retirement outcome.

        A concurrent expired holder may be retired even when *retire_item_id* is
        absent. The result describes the successful write, not that preflight hint.
        """

    @abstractmethod
    def list_for_user(
        self,
        user_id: str,
        *,
        statuses: frozenset[str] | None = None,
        created_after: int | None = None,
        after: tuple[int, str] | None = None,
        limit: int = 50,
    ) -> tuple[list[InboxItem], tuple[int, str] | None]:
        """Return the owner's items, newest first.

        :param user_id: The owner.
        :param statuses: Only items in these statuses; ``None`` for all.
        :param created_after: Only items posted at or after this epoch second.
        :param after: Cursor ``(created_at, id)`` from a previous page.
        :param limit: Page size.
        :returns: The page and the cursor for the next page, or ``None`` at the end.
        """

    def list_for_user_with_unread_count(
        self,
        user_id: str,
        *,
        statuses: frozenset[str] | None = None,
        created_after: int | None = None,
        after: tuple[int, str] | None = None,
        limit: int = 50,
    ) -> tuple[list[InboxItem], tuple[int, str] | None, int | None]:
        """Like :meth:`list_for_user`, with the owner's unread total if the reads prove it.

        Return ``None`` for the total when a separate :meth:`count_unread` is needed.
        """
        items, cursor = self.list_for_user(
            user_id, statuses=statuses, created_after=created_after, after=after, limit=limit
        )
        return items, cursor, None

    @abstractmethod
    def count_unread(self, user_id: str, *, limit: int) -> int:
        """Return how many of the owner's items are unread, counting at most *limit*.

        :param user_id: The owner.
        :param limit: Largest count to return, which bounds the rows scanned.
        """

    @abstractmethod
    def mark_read_batch(
        self,
        user_id: str,
        *,
        agent_id: str | None = None,
        after: tuple[int, str] | None = None,
        limit: int,
        dismiss: bool = False,
        newer_than: tuple[int, str] | None = None,
        now: int | None = None,
    ) -> MarkReadBatch:
        """Mark read — or, with *dismiss*, close — one bounded batch of the
        owner's items, newest first.

        Mark-read mode reads at most *limit* unread items after *after* over
        the owner's status index and marks read those *agent_id* posted (all
        of them when ``None``); only unread items change, so a resolved item
        stays closed. Dismiss mode walks one bounded page over the owner's
        creation index — immutable ordering keys, so no status flip can be
        missed — and closes every still-open item in that page with the
        ``not_now`` resolution, advancing the cursor over closed rows too.
        A write re-checks each item's status, so an item resolved
        concurrently keeps its resolution, action index, and feedback. Call
        again with the returned cursor until it is ``None``.

        :param user_id: The owner.
        :param agent_id: Hex UUID of the posting agent to limit it to, or
            ``None`` for every agent.
        :param after: Cursor ``(created_at, id)`` from the previous batch.
        :param limit: Most items to read in this batch.
        :param dismiss: Close open items with the ``not_now`` resolution
            instead of marking them read.
        :param newer_than: Exclusive lower bound on ``created_at``/``id``:
            the walk covers only rows strictly newer than this key. Set when
            a pass's newer items are being caught up after its older range.
        :param now: Current epoch seconds, stamped on dismissed items'
            ``resolved_at``; defaults to the store's clock.
        :returns: The ids it changed, the cursor for the next batch (``None``
            once no item is left past this one), and the newest scanned row's
            key as ``first_cursor`` on a walk that starts at the newest.
        """

    @abstractmethod
    def withdraw(
        self, item_id: str, user_id: str, *, source_session_id: str, now: int
    ) -> tuple[InboxItem, bool] | None:
        """Dismiss the session's open post. Return the item and whether it changed,
        or ``None`` for missing items, other owners or sources, and server cards."""

    @abstractmethod
    def snooze(self, item_id: str, user_id: str, *, until: int) -> InboxItem | None:
        """Hide an open item until *until*, when it comes back unread and on top.

        *until* becomes its ``created_at``; a past time brings it back at once, read.
        Meanwhile its status is ``"snoozed"``, and only a listing of those or of every
        status has it. Read marks and dismissing in bulk skip it.

        :returns: The item, unchanged if it is closed, or ``None`` if missing or owned
            by someone else.
        """

    @abstractmethod
    def update(
        self,
        item_id: str,
        user_id: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolution_action: int | None = None,
        feedback_text: str | None = None,
        now: int,
    ) -> InboxItem | None:
        """Apply the owner's response to an item.

        Setting a resolution other than ``"none"`` stamps ``resolved_at``.
        Without a resolution, *status* changes only an open (unread or read)
        item, so a late read mark cannot reopen a resolved one.

        :param item_id: Hex UUID of the item.
        :param user_id: The owner the item must belong to.
        :param status: New status, or ``None`` to keep it.
        :param resolution: New resolution, or ``None`` to keep it.
        :param resolution_action: Index of the action taken, stored with the resolution.
        :param feedback_text: New comment, or ``None`` to keep it.
        :param now: Current epoch seconds.
        :returns: The updated item, or ``None`` if missing or owned by someone else.
        :raises InboxItemTooLargeError: If *feedback_text* is too large to store.
        """
