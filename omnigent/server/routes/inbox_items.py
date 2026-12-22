"""Routes for Inbox items: suggestions an agent posts to its owner's Inbox.

``POST /v1/inbox/items`` is for agents only: the request must come from a
session the caller owns, through that session's runner, and the session's
agent must enable the ``user_inbox`` tool group. ``GET``, ``PATCH`` and
``POST /v1/inbox/items/mark-read`` serve the owner's Inbox.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import re
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.db.db_models import INBOX_MAX_STORED_BYTES
from omnigent.debug_logging import debug_event
from omnigent.entities import InboxItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.workflow import _find_spec_by_name
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.inbox_dedupe import (
    DedupeInputs,
    InvalidLinkError,
    canonical_link,
    dedupe_key,
    find_duplicate,
    log_post_decision,
    normalize_topic,
    server_card_key,
)
from omnigent.server.inbox_media import MAX_MEDIA_BLOCKS, InboxMediaBlock, stored_media
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores import AgentStore, ConversationStore, PermissionStore
from omnigent.stores.inbox_item_store import (
    INBOX_ITEMS_PER_SESSION,
    DuplicateInboxItemError,
    InboxItemStore,
    InboxItemTooLargeError,
    InboxSessionCapError,
    NewInboxItem,
)

_logger = logging.getLogger(__name__)

MAX_ITEMS_PER_SESSION = INBOX_ITEMS_PER_SESSION
MAX_ACTIONS_PER_ITEM = 3
# Most characters of feedback one answer may carry. Even this many four-byte
# characters stay well under the stored-size limit.
MAX_FEEDBACK_CHARS = 2000
# The unread badge counts up to this many; GET reports when the count is capped.
UNREAD_COUNT_LIMIT = 100
# Unread items one mark-read call reads, so each call is one bounded transaction.
MARK_READ_BATCH_LIMIT = 100
_POST_ACTION = "Inbox posts"
# Every terminal notification card shares one topic; its terminal link tells them apart.
TERMINAL_NOTIFICATION_TOPIC = "terminal-notification"
# Characters that would make a program's text render as Markdown instead of as written.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!<>|~])")
_ITEM_ID = re.compile(r"[0-9a-f]{32}")
_CURSOR = re.compile(r"([0-9]{1,19}):([0-9a-f]{32})")
# Largest value a signed 64-bit (BIGINT) timestamp column holds.
MAX_EPOCH = 2**63 - 1
# Matches the ``topic`` column, measured after normalization.
MAX_TOPIC_CHARS = 128
# Names the stored-size limit, so an agent whose post is refused knows to shorten it.
_STORED_SIZE_LIMIT = f"at most {INBOX_MAX_STORED_BYTES:,} bytes after compression"

InboxItemKind = Literal["followup", "info", "reminder"]
InboxItemStatus = Literal["unread", "read", "done", "dismissed"]
InboxItemResolution = Literal[
    "none", "action_taken", "already_done", "useful", "not_relevant", "incorrect", "not_now"
]
# The status each resolution moves an item to; "none" reopens it.
_RESOLUTION_STATUS: dict[str, str] = {
    "none": "read",
    "action_taken": "done",
    "already_done": "done",
    "useful": "dismissed",
    "not_relevant": "dismissed",
    "incorrect": "dismissed",
    "not_now": "dismissed",
}


class InboxItemLink(BaseModel):
    """One evidence link on an item.

    A ``terminal`` link names a session in ``ref`` and one of its named
    terminals in ``terminal`` and ``terminal_session``; opening it shows that
    terminal's tab.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["session", "pr", "url", "terminal"]
    ref: str = Field(min_length=1, max_length=2048)
    label: str | None = Field(default=None, max_length=200)
    terminal: str | None = Field(default=None, min_length=1, max_length=200)
    terminal_session: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _terminal_fields_match_type(self) -> InboxItemLink:
        has_terminal = self.terminal is not None or self.terminal_session is not None
        if self.type == "terminal" and (self.terminal is None or self.terminal_session is None):
            raise ValueError("terminal links need terminal and terminal_session")
        if self.type != "terminal" and has_terminal:
            raise ValueError("only terminal links take terminal and terminal_session")
        return self


class InboxItemAction(BaseModel):
    """An agent-defined action: a button that opens a session prefilled with ``prompt``."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=60)
    prompt: str = Field(min_length=1, max_length=4000)


class CreateInboxItemRequest(BaseModel):
    """Body for ``POST /v1/inbox/items``."""

    model_config = ConfigDict(extra="forbid")

    kind: InboxItemKind
    title: str = Field(min_length=1, max_length=200)
    body_md: str = Field(min_length=1, max_length=8000)
    links: list[InboxItemLink] = Field(default_factory=list, max_length=10)
    actions: list[InboxItemAction] = Field(default_factory=list, max_length=MAX_ACTIONS_PER_ITEM)
    media: list[InboxMediaBlock] = Field(default_factory=list, max_length=MAX_MEDIA_BLOCKS)
    topic: str = Field(min_length=1, max_length=100)
    expires_at: int | None = Field(default=None, gt=0, le=MAX_EPOCH)


class TerminalNotificationRequest(BaseModel):
    """Body for ``POST /v1/inbox/terminal-notifications``.

    A runner sends it when a program in one of the session's named terminals
    raises an OSC 9 or OSC 777 notification.
    """

    model_config = ConfigDict(extra="forbid")

    terminal: str = Field(min_length=1, max_length=200)
    terminal_session: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, max_length=200)
    body: str = Field(default="", max_length=2000)


def _plain_markdown(text: str) -> str:
    """Escape *text* so the Inbox shows a program's words as written."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", text)


class UpdateInboxItemRequest(BaseModel):
    """Body for ``PATCH /v1/inbox/items/{item_id}``.

    ``status`` marks an open item read or unread. ``resolution`` closes an item
    (or reopens it with ``"none"``) and moves its status to match;
    ``"action_taken"`` also needs ``resolution_action``, the action's index.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["unread", "read"] | None = None
    resolution: InboxItemResolution | None = None
    resolution_action: int | None = Field(default=None, ge=0, lt=MAX_ACTIONS_PER_ITEM)
    feedback_text: str | None = Field(default=None, max_length=MAX_FEEDBACK_CHARS)

    @model_validator(mode="after")
    def _check_combination(self) -> UpdateInboxItemRequest:
        if self.status is not None and self.resolution is not None:
            raise ValueError("set status or resolution, not both")
        if (self.resolution == "action_taken") != (self.resolution_action is not None):
            raise ValueError("resolution_action goes only with resolution action_taken")
        return self


class MarkAllReadRequest(BaseModel):
    """Body for ``POST /v1/inbox/items/mark-read``.

    ``agent_id`` limits the mark to one posting agent's items, as the web
    Inbox does on that agent's tab. Each call marks one bounded batch; pass the
    reply's ``next_cursor`` as ``after`` until it is ``null``.
    """

    model_config = ConfigDict(extra="forbid")

    agent_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    after: str | None = Field(default=None, max_length=64)


def _item_json(item: InboxItem) -> dict[str, Any]:
    # Content is already JSON; response serialization owns the recursive walk.
    return {field.name: getattr(item, field.name) for field in dataclasses.fields(item)}


def _parse_cursor(after: str | None) -> tuple[int, str] | None:
    if after is None:
        return None
    match = _CURSOR.fullmatch(after)
    if match is None or int(match.group(1)) > MAX_EPOCH:
        raise OmnigentError("Invalid Inbox cursor", code=ErrorCode.INVALID_INPUT)
    return int(match.group(1)), match.group(2)


def create_inbox_items_router(
    store: InboxItemStore,
    *,
    enabled: Callable[[str], bool],
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    agent_cache: Any,
    permission_store: PermissionStore | None = None,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the Inbox items router.

    :param store: Store for Inbox items.
    :param enabled: Whether Inbox items are on for the caller, given the caller's
        user id; every route returns 404 when it is false.
    :param conversation_store: Store used to load the posting session.
    :param agent_store: Store used to load that session's agent.
    :param agent_cache: Cache used to load the agent's spec.
    :param permission_store: Permission store; ``None`` when auth is off.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    :returns: The configured router.
    """

    def _owner(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    async def require_enabled(request: Request) -> None:
        if not await asyncio.to_thread(enabled, _owner(request)):
            raise HTTPException(status_code=404, detail="not found")

    router = APIRouter(dependencies=[Depends(require_enabled)])

    def _posting_agent(source_session_id: str) -> str:
        """Return the source session's agent id, if it may post."""
        conversation = conversation_store.get_conversation(source_session_id)
        agent = (
            agent_store.get(conversation.agent_id)
            if conversation is not None and conversation.agent_id
            else None
        )
        if conversation is None or agent is None:
            raise OmnigentError(
                "Inbox posts require the session's agent", code=ErrorCode.FORBIDDEN
            )
        spec = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        ).spec
        # A named child session runs its sub-agent's spec, whose tool groups
        # are the ones the runner registered; it may sit anywhere in the tree.
        sub_agent_name = conversation.sub_agent_name
        if sub_agent_name:
            spec = _find_spec_by_name(spec, sub_agent_name)
            if spec is None:
                raise OmnigentError(
                    "Inbox posts require the session's agent", code=ErrorCode.FORBIDDEN
                )
        if not spec.tool_groups.user_inbox:
            raise OmnigentError(
                "Inbox posts require an agent with the user_inbox tool group",
                code=ErrorCode.FORBIDDEN,
            )
        return agent.id

    @router.post("/inbox/items")
    async def create_inbox_item(request: Request, body: CreateInboxItemRequest) -> dict[str, Any]:
        """Post an item to the caller's Inbox, or return the item it repeats."""
        owner = _owner(request)
        source_session_id = await asyncio.to_thread(
            lambda: require_agent_origin(
                request,
                action=_POST_ACTION,
                owner=owner,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                required=True,
            )
        )
        assert source_session_id is not None
        agent_id = await asyncio.to_thread(_posting_agent, source_session_id)

        links = [link.model_dump(exclude_none=True) for link in body.links]
        try:
            # Every link is validated; the first one names what the item is about.
            canonical = [canonical_link(link) for link in links]
        except InvalidLinkError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        primary_link = canonical[0] if canonical else None
        inputs = DedupeInputs(
            kind=body.kind, primary_link=primary_link, topic=normalize_topic(body.topic)
        )
        if not inputs.topic or len(inputs.topic) > MAX_TOPIC_CHARS:
            raise OmnigentError(
                f"topic must contain a word and be at most {MAX_TOPIC_CHARS} characters "
                "once lowercased",
                code=ErrorCode.INVALID_INPUT,
            )
        match = await asyncio.to_thread(
            lambda: find_duplicate(store, owner, inputs, now=int(time.time()))
        )
        log_post_decision(inputs, match)
        if match.existing is not None:
            return {"item": _item_json(match.existing), "duplicate": True}
        try:
            media = stored_media(body.media)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        new_item = NewInboxItem(
            user_id=owner,
            source_session_id=source_session_id,
            agent_id=agent_id,
            kind=body.kind,
            title=body.title,
            body_md=body.body_md,
            links=links,
            actions=[action.model_dump() for action in body.actions],
            media=media,
            primary_link=inputs.primary_link,
            topic=inputs.topic,
            dedupe_key=dedupe_key(inputs),
            expires_at=body.expires_at,
        )
        retire = match.expired.id if match.expired is not None else None
        try:
            created = await asyncio.to_thread(
                lambda: store.create_with_result(new_item, retire_item_id=retire)
            )
            item = created.item
        except DuplicateInboxItemError:
            # A concurrent post with the same key won the insert.
            existing = await asyncio.to_thread(store.get_by_dedupe_key, owner, new_item.dedupe_key)
            if existing is None:
                raise
            return {"item": _item_json(existing), "duplicate": True}
        except InboxSessionCapError as exc:
            raise OmnigentError(
                f"This session already posted {MAX_ITEMS_PER_SESSION} Inbox items",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        except InboxItemTooLargeError as exc:
            raise OmnigentError(
                "The item's body, links, actions, or media are too large to store "
                f"({_STORED_SIZE_LIMIT})",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        with contextlib.suppress(Exception):
            _logger.info(
                "Inbox item posted",
                extra=debug_event(
                    "inbox_item_posted",
                    user_id=owner,
                    session_id=source_session_id,
                    item_id=item.id,
                    kind=item.kind,
                    replaced_expired=created.replaced_expired,
                ),
            )
        return {"item": _item_json(item), "duplicate": False}

    @router.post("/inbox/terminal-notifications")
    async def create_terminal_notification(
        request: Request, body: TerminalNotificationRequest
    ) -> dict[str, Any]:
        """Show a terminal program's notification as an Inbox card for its terminal.

        The server owns the card, so the session's agent needs no Inbox tool group
        and the session's cap never refuses it. Each terminal keeps one unread
        card: a notification while it is unread is a duplicate, and one after it
        was read or resolved replaces it.
        """
        owner = _owner(request)
        source_session_id = await asyncio.to_thread(
            lambda: require_agent_origin(
                request,
                action=_POST_ACTION,
                owner=owner,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                required=True,
            )
        )
        assert source_session_id is not None
        conversation = await asyncio.to_thread(
            conversation_store.get_conversation, source_session_id
        )
        if conversation is None or not conversation.agent_id:
            raise OmnigentError(
                "Terminal notifications require the session's agent", code=ErrorCode.FORBIDDEN
            )
        link = {
            "type": "terminal",
            "ref": source_session_id,
            "terminal": body.terminal,
            "terminal_session": body.terminal_session,
        }
        try:
            primary_link = canonical_link(link)
        except InvalidLinkError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        inputs = DedupeInputs(
            kind="info", primary_link=primary_link, topic=TERMINAL_NOTIFICATION_TOPIC
        )
        key = server_card_key(inputs)
        existing = await asyncio.to_thread(store.get_by_dedupe_key, owner, key)
        if existing is not None and existing.status == "unread":
            return {"item": _item_json(existing), "duplicate": True}
        label = f"{body.terminal} · {body.terminal_session}"
        text = body.body.strip()
        new_item = NewInboxItem(
            user_id=owner,
            source_session_id=source_session_id,
            agent_id=conversation.agent_id,
            kind="info",
            title=(body.title or "").strip() or label,
            body_md=_plain_markdown(text) if text else f"{_plain_markdown(label)} needs you.",
            links=[{**link, "label": label}],
            actions=[],
            media=[],
            primary_link=primary_link,
            topic=TERMINAL_NOTIFICATION_TOPIC,
            dedupe_key=key,
        )
        try:
            created = await asyncio.to_thread(
                lambda: store.create_with_result(
                    new_item, retire_item_id=existing.id if existing is not None else None
                )
            )
        except DuplicateInboxItemError:
            # A concurrent notification for the same terminal won the insert.
            winner = await asyncio.to_thread(store.get_by_dedupe_key, owner, key)
            if winner is None:
                raise
            return {"item": _item_json(winner), "duplicate": True}
        except InboxItemTooLargeError as exc:
            raise OmnigentError(
                f"The notification is too large to store ({_STORED_SIZE_LIMIT})",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        with contextlib.suppress(Exception):
            _logger.info(
                "Terminal notification posted",
                extra=debug_event(
                    "inbox_terminal_notification_posted",
                    user_id=owner,
                    session_id=source_session_id,
                    item_id=created.item.id,
                    replaced_read_item=existing is not None,
                ),
            )
        return {"item": _item_json(created.item), "duplicate": False}

    @router.get("/inbox/items")
    async def list_inbox_items(
        request: Request,
        status: Annotated[list[InboxItemStatus] | None, Query()] = None,
        created_after: int | None = Query(default=None, ge=0, le=MAX_EPOCH),
        after: str | None = Query(default=None, max_length=64),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        """List the caller's items, newest first, with a bounded unread count."""
        owner = _owner(request)
        cursor = _parse_cursor(after)
        items, next_cursor, unread = await asyncio.to_thread(
            store.list_for_user_with_unread_count,
            owner,
            statuses=frozenset(status) if status else None,
            created_after=created_after,
            after=cursor,
            limit=limit,
        )
        if unread is None:
            unread = await asyncio.to_thread(store.count_unread, owner, limit=UNREAD_COUNT_LIMIT)
        return {
            "data": [_item_json(item) for item in items],
            "next_cursor": f"{next_cursor[0]}:{next_cursor[1]}" if next_cursor else None,
            "unread_count": min(unread, UNREAD_COUNT_LIMIT),
            "unread_count_capped": unread >= UNREAD_COUNT_LIMIT,
        }

    @router.post("/inbox/items/mark-read")
    async def mark_inbox_items_read(request: Request, body: MarkAllReadRequest) -> dict[str, Any]:
        """Mark one batch of the caller's unread items read, and report the unread total after."""
        owner = _owner(request)
        cursor = _parse_cursor(body.after)
        marked, next_cursor = await asyncio.to_thread(
            lambda: store.mark_read_batch(
                owner, agent_id=body.agent_id, after=cursor, limit=MARK_READ_BATCH_LIMIT
            )
        )
        if marked:
            with contextlib.suppress(Exception):
                _logger.info(
                    "Inbox response recorded",
                    extra=debug_event(
                        "inbox_item_updated",
                        user_id=owner,
                        operation="mark_read_batch",
                        resolution="mark_read",
                        action_index="none",
                        status="read",
                        item_count=len(marked),
                    ),
                )
        unread = await asyncio.to_thread(
            lambda: store.count_unread(owner, limit=UNREAD_COUNT_LIMIT)
        )
        return {
            "marked_ids": marked,
            "next_cursor": f"{next_cursor[0]}:{next_cursor[1]}" if next_cursor else None,
            "unread_count": unread,
            "unread_count_capped": unread >= UNREAD_COUNT_LIMIT,
        }

    @router.patch("/inbox/items/{item_id}")
    async def update_inbox_item(
        request: Request, item_id: str, body: UpdateInboxItemRequest
    ) -> dict[str, Any]:
        """Record the caller's response to one of their items."""
        owner = _owner(request)
        if _ITEM_ID.fullmatch(item_id) is None:
            raise OmnigentError("Inbox item not found", code=ErrorCode.NOT_FOUND)
        if body.resolution_action is not None:
            current = await asyncio.to_thread(store.get, item_id, owner)
            if current is not None and body.resolution_action >= len(current.actions):
                raise OmnigentError("No such action on this item", code=ErrorCode.INVALID_INPUT)
        status = (
            _RESOLUTION_STATUS[body.resolution] if body.resolution is not None else body.status
        )
        try:
            item = await asyncio.to_thread(
                lambda: store.update(
                    item_id,
                    owner,
                    status=status,
                    resolution=body.resolution,
                    resolution_action=body.resolution_action,
                    feedback_text=body.feedback_text,
                    now=int(time.time()),
                )
            )
        except InboxItemTooLargeError as exc:
            raise OmnigentError(
                f"feedback_text is too large to store ({_STORED_SIZE_LIMIT})",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if item is None:
            raise OmnigentError("Inbox item not found", code=ErrorCode.NOT_FOUND)
        # A late read/unread PATCH cannot reopen a resolved item.
        if body.resolution is not None or (body.status is not None and item.status == body.status):
            with contextlib.suppress(Exception):
                _logger.info(
                    "Inbox response recorded",
                    extra=debug_event(
                        "inbox_item_updated",
                        user_id=owner,
                        session_id=item.source_session_id,
                        item_id=item.id,
                        operation="patch",
                        resolution=body.resolution
                        if body.resolution is not None
                        else f"mark_{body.status}",
                        action_index=body.resolution_action
                        if body.resolution_action is not None
                        else "none",
                        status=item.status,
                        item_count=1,
                    ),
                )
        # The caller's unread total after this change, so a client can set its
        # badge from the server's count instead of inferring the move from a
        # page it fetched at some unknown point during the request.
        unread = await asyncio.to_thread(
            lambda: store.count_unread(owner, limit=UNREAD_COUNT_LIMIT)
        )
        return {
            **_item_json(item),
            "unread_count": unread,
            "unread_count_capped": unread >= UNREAD_COUNT_LIMIT,
        }

    return router
