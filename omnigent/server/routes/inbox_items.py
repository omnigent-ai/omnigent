"""Routes for Inbox items: suggestions an agent posts to its owner's Inbox.

Posting or withdrawing an item is for agents only: the request must come from a
session the caller owns, through that session's runner, and the session's
agent must enable the ``user_inbox`` tool group. ``GET``, ``PATCH`` and
``POST /v1/inbox/items/mark-read`` serve the owner's Inbox, and the answer route
sends what the owner replies to the session that posted the item.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import re
import time
import uuid
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from omnigent.db.db_models import INBOX_MAX_STORED_BYTES
from omnigent.debug_logging import debug_event
from omnigent.entities import InboxItem
from omnigent.entities.workflow_questions import answers_from_content
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.workflow import _find_spec_by_name
from omnigent.server.auth import LEVEL_EDIT, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.inbox_dedupe import (
    DedupeInputs,
    InvalidLinkError,
    canonical_link,
    dedupe_key,
    find_duplicate,
    log_post_decision,
    normalize_topic,
)
from omnigent.server.inbox_media import MAX_MEDIA_BLOCKS, InboxMediaBlock, stored_media
from omnigent.server.proactive_agent import PROACTIVE_AGENT_IDS
from omnigent.server.routes._agent_origin import is_agent_connection, require_agent_origin
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes.sessions.routes_events import _raise_if_runner_on_another_replica
from omnigent.server.startup_inputs import deliver_turn_result, input_content, session_inputs
from omnigent.stores import AgentStore, ConversationStore, PermissionStore
from omnigent.stores.inbox_item_store import (
    INBOX_ITEMS_PER_SESSION,
    DuplicateInboxItemError,
    InboxItemStore,
    InboxItemTooLargeError,
    InboxSessionCapError,
    NewInboxItem,
)
from omnigent.util.session_lifecycle import is_session_closed
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

MAX_ITEMS_PER_SESSION = INBOX_ITEMS_PER_SESSION
MAX_ACTIONS_PER_ITEM = 3
# Most characters of feedback one answer may carry. Even this many four-byte
# characters stay well under the stored-size limit.
MAX_FEEDBACK_CHARS = 2000
# An answer reaches its session whole; the item keeps the first MAX_FEEDBACK_CHARS of it.
MAX_ANSWER_CHARS = 10_000
# The unread badge counts up to this many; GET reports when the count is capped.
UNREAD_COUNT_LIMIT = 100
# Unread items one mark-read call reads, so each call is one bounded transaction.
MARK_READ_BATCH_LIMIT = 100
_ITEM_ID = re.compile(r"[0-9a-f]{32}")
_CURSOR = re.compile(r"([0-9]{1,19}):([0-9a-f]{32})")
# Largest value a signed 64-bit (BIGINT) timestamp column holds.
MAX_EPOCH = 2**63 - 1
# Matches the ``topic`` column, measured after normalization.
MAX_TOPIC_CHARS = 128
# Names the stored-size limit, so an agent whose post is refused knows to shorten it.
_STORED_SIZE_LIMIT = f"at most {INBOX_MAX_STORED_BYTES:,} bytes after compression"

InboxItemKind = Literal["followup", "info", "reminder", "decision"]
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
    """One evidence link on an item."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["session", "pr", "url"]
    ref: str = Field(min_length=1, max_length=2048)
    label: str | None = Field(default=None, max_length=200)


# C0 controls Claude Code's terminal drops, which would otherwise hide a leading "!".
_DROPPED_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_HARNESS_EXIT_WORDS = frozenset({"exit", "quit", ":q", ":q!", ":wq", ":wq!"})


def _is_harness_command(prompt: str) -> bool:
    """Whether some harness would run *prompt* itself instead of giving it to the model."""
    text = _DROPPED_CONTROLS.sub("", prompt).strip()
    return text.startswith(("!", "/")) or text in _HARNESS_EXIT_WORDS


class InboxItemAction(BaseModel):
    """
    An agent-defined action: a button carrying ``prompt``.

    ``target`` says where the prompt goes. ``"new_session"`` (the default when
    omitted) opens a new session prefilled with it; ``"source_session"`` sends
    it as the user's message to the session that posted the item.
    """

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=60)
    prompt: str = Field(min_length=1, max_length=4000)
    target: Literal["source_session", "new_session"] | None = None

    @model_validator(mode="after")
    def _reply_is_plain_text(self) -> InboxItemAction:
        # The agent writes the prompt but it runs as the user's own input, where a
        # direct shell command bypasses the session's tool policies.
        if self.target == "source_session" and _is_harness_command(self.prompt):
            raise ValueError(
                "a source_session prompt must be a plain message, not a shell (!) or slash (/) "
                "command"
            )
        return self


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

    @model_validator(mode="after")
    def _only_a_decision_asks(self) -> CreateInboxItemRequest:
        asks = sum(block.type == "questions" for block in self.media)
        if asks != (self.kind == "decision"):
            raise ValueError("a decision carries one questions block, and no other kind has any")
        return self


AnswerText = Annotated[str, Field(min_length=1, max_length=MAX_ANSWER_CHARS)]


class AnswerInboxItemRequest(BaseModel):
    """Body for ``POST /v1/sessions/{session_id}/inbox-items/{item_id}/answer``.

    ``answers`` holds a decision's answers by question text: an option's label or the
    person's own words. ``note`` adds to them, or alone replies to any item.
    ``dismissed`` closes a decision unanswered and tells its session so.
    """

    model_config = ConfigDict(extra="forbid")

    answers: dict[str, AnswerText] = Field(default_factory=dict)
    note: AnswerText | None = None
    dismissed: bool = False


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

    One bounded batch of the owner's items; ``agent_id`` scopes it to one
    posting agent, ``dismiss`` closes open items with ``not_now`` instead of
    marking them read, and ``after``/``newer_than`` bound the walk's range.
    """

    model_config = ConfigDict(extra="forbid")

    agent_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    after: str | None = Field(default=None, max_length=64)
    dismiss: bool = False
    newer_than: str | None = Field(default=None, max_length=64)


def _item_json(item: InboxItem) -> dict[str, Any]:
    # Content is already JSON; response serialization owns the recursive walk.
    return {field.name: getattr(item, field.name) for field in dataclasses.fields(item)}


def _log_item_update(
    item: InboxItem, operation: str, resolution: str, action_index: int | None = None
) -> None:
    with contextlib.suppress(Exception):
        _logger.info(
            "Inbox response recorded",
            extra=debug_event(
                "inbox_item_updated",
                user_id=item.user_id,
                session_id=item.source_session_id,
                item_id=item.id,
                operation=operation,
                resolution=resolution,
                action_index=action_index if action_index is not None else "none",
                status=item.status,
                item_count=1,
            ),
        )


def _answer_text(item: InboxItem, body: AnswerInboxItemRequest) -> tuple[str, str | None]:
    """The message *body* sends to the item's session, and what the item keeps of it."""
    title = " ".join(item.title.split())
    if body.dismissed and item.kind == "decision":
        return (
            f'[The user dismissed your Inbox question "{title}" without answering]\n'
            "Don't ask it again unless they bring it up. Go on where a choice is safe to undo."
        ), None
    questions = next(
        (block["questions"] for block in item.media if block.get("type") == "questions"), []
    )
    answers = answers_from_content(questions, body.answers)
    if not body.note and not any(answer["answer"] for answer in answers):
        raise OmnigentError("Answer a question or write a note", code=ErrorCode.INVALID_INPUT)
    lines = []
    for answer in answers:
        lines += [f"Q: {answer['question']}", f"A: {answer['answer'] or '(skipped)'}"]
    if body.note:
        lines.append(f"Note: {body.note}" if lines else body.note)
    kept = "\n".join(lines)
    about = "Answer to your Inbox question" if questions else "Reply to your Inbox item"
    return f'[{about} "{title}"]\n{kept}', kept[:MAX_FEEDBACK_CHARS]


async def _send_to_source(
    app: FastAPI,
    conversation_store: ConversationStore,
    item: InboxItem,
    text: str,
    user_id: str | None,
) -> tuple[Literal["sent", "saved"], str]:
    """Save *text* as the next message of the session that posted *item*, and send it.

    :returns: ``"saved"`` when the session gets it only once its host is back, and the
        text the session has: an earlier answer, if one got there first.
    """
    conv = await asyncio.to_thread(conversation_store.get_conversation, item.source_session_id)
    inputs = session_inputs(app)
    result: Literal["delivering", "saved", False] | None = False
    input_id = uuid.uuid5(uuid.NAMESPACE_URL, f"inbox-answer:{item.id}").hex
    if (
        conv is not None
        and inputs is not None
        and not is_session_closed(conv.labels, conv.title, conversation_id=conv.id)
    ):
        if app.state.host_sharded:
            await _raise_if_runner_on_another_replica(conv, app.state, conversation_store)
        away = not conv.archived and not inputs.drains_here(app, conv)
        # With the feature off, nothing delivers an answer once its host is back.
        if away and not app.state.inbox_decisions_available():
            result = None
        else:
            result = await deliver_turn_result(
                app, inputs, conv, text, user_id=user_id, stable_id=input_id, user_authored=True
            )
    if conv is None or inputs is None or result is False:
        raise OmnigentError(
            "The session that posted this is archived or closed, so it can't take your answer",
            code=ErrorCode.CONFLICT,
        )
    saved = await asyncio.to_thread(conversation_store.get_item, conv.id, input_id)
    if result is None and saved is None:
        raise OmnigentError(
            "The session that posted this can't be reached, so your answer wasn't sent. "
            "Try again later.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    # A host that came back during the save looked for saved answers before this one was there.
    if result is None and await inputs.deliver_pending(app, conv.id):
        result = "delivering"
    return (
        "sent" if result == "delivering" else "saved",
        text if saved is None else input_content(saved)[0]["text"],
    )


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
    decisions_enabled: Callable[[], bool] = lambda: False,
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
    :param decisions_enabled: Whether agents may post decisions and people may reply to
        other items. When off, a decision posted earlier takes an answer only while its
        session's host is connected.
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

    def _inbox_agent(request: Request, owner: str, action: str) -> tuple[str, str]:
        source_session_id = require_agent_origin(
            request,
            action=action,
            owner=owner,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=True,
        )
        assert source_session_id is not None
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
        return source_session_id, agent.id

    @router.post("/inbox/items")
    async def create_inbox_item(request: Request, body: CreateInboxItemRequest) -> dict[str, Any]:
        """Post an item to the caller's Inbox, or return the item it repeats."""
        owner = _owner(request)
        source_session_id, agent_id = await asyncio.to_thread(
            _inbox_agent, request, owner, "Inbox posts"
        )
        if body.kind == "decision" and not decisions_enabled():
            raise OmnigentError(
                "This server does not take Inbox questions", code=ErrorCode.INVALID_INPUT
            )
        # Its session is hidden from the viewer, so a reply into it would be unseen.
        if normalize_uuid(agent_id) in PROACTIVE_AGENT_IDS:
            if body.kind == "decision":
                raise OmnigentError(
                    "Omni Advisor items cannot ask questions", code=ErrorCode.INVALID_INPUT
                )
            if any(action.target == "source_session" for action in body.actions):
                raise OmnigentError(
                    "Omni Advisor items cannot use target 'source_session'; omit target",
                    code=ErrorCode.INVALID_INPUT,
                )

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
            actions=[action.model_dump(exclude_none=True) for action in body.actions],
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
            if exc.retry_after_s is None:
                message = (
                    f"This session already has {MAX_ITEMS_PER_SESSION} open Inbox items. "
                    "Withdraw one that no longer matters, or wait for the user to answer one."
                )
            else:
                hours = (exc.retry_after_s + 3599) // 3600
                message = (
                    f"This session has posted {MAX_ITEMS_PER_SESSION} Inbox items in the last "
                    f"24 hours, the most allowed. It can post again in about {hours} "
                    f"{'hour' if hours == 1 else 'hours'}."
                )
            raise OmnigentError(message, code=ErrorCode.INVALID_INPUT) from exc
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
        """Mark one batch of the caller's unread items read — or, with
        ``dismiss``, close its open items with the ``not_now`` resolution — and
        report the unread total after."""
        owner = _owner(request)
        cursor = _parse_cursor(body.after)
        newer_than_cursor = _parse_cursor(body.newer_than)
        batch = await asyncio.to_thread(
            lambda: store.mark_read_batch(
                owner,
                agent_id=body.agent_id,
                after=cursor,
                limit=MARK_READ_BATCH_LIMIT,
                dismiss=body.dismiss,
                newer_than=newer_than_cursor,
                now=int(time.time()),
            )
        )
        marked, next_cursor = batch.ids, batch.next_cursor
        if marked:
            with contextlib.suppress(Exception):
                _logger.info(
                    "Inbox response recorded",
                    extra=debug_event(
                        "inbox_item_updated",
                        user_id=owner,
                        operation="mark_read_batch",
                        resolution="not_now" if body.dismiss else "mark_read",
                        action_index="none",
                        status="dismissed" if body.dismiss else "read",
                        item_count=len(marked),
                    ),
                )
        unread = await asyncio.to_thread(
            lambda: store.count_unread(owner, limit=UNREAD_COUNT_LIMIT)
        )
        return {
            "marked_ids": marked,
            "next_cursor": f"{next_cursor[0]}:{next_cursor[1]}" if next_cursor else None,
            "first_cursor": (
                f"{batch.first_cursor[0]}:{batch.first_cursor[1]}" if batch.first_cursor else None
            ),
            "unread_count": unread,
            "unread_count_capped": unread >= UNREAD_COUNT_LIMIT,
        }

    @router.post("/inbox/items/{item_id}/withdraw", include_in_schema=False)
    async def withdraw_inbox_item(request: Request, item_id: str) -> dict[str, Any]:
        """Withdraw this session's open post; return an already closed item unchanged."""
        owner = _owner(request)
        source, _ = await asyncio.to_thread(_inbox_agent, request, owner, "Inbox withdrawals")
        if _ITEM_ID.fullmatch(item_id) is None:
            raise OmnigentError("Inbox item not found", code=ErrorCode.NOT_FOUND)
        result = await asyncio.to_thread(
            store.withdraw, item_id, owner, source_session_id=source, now=int(time.time())
        )
        if result is None:
            raise OmnigentError("Inbox item not found", code=ErrorCode.NOT_FOUND)
        item, withdrawn = result
        if withdrawn:
            _log_item_update(item, "withdraw", "withdrawn")
        return {"item": _item_json(item), "withdrawn": withdrawn}

    # Under the session's path, so the request reaches the replica that holds its host.
    @router.post("/sessions/{session_id}/inbox-items/{item_id}/answer")
    async def answer_inbox_item(
        request: Request, session_id: str, item_id: str, body: AnswerInboxItemRequest
    ) -> dict[str, Any]:
        """Send the caller's answer to the session that posted the item, then close the item.

        The answer is saved as the session's next message before the item closes, so it
        outlives a crash, and a host that is away gets it once it is back.
        """
        user_id = require_user(request, auth_provider)
        owner = _owner(request)
        if is_agent_connection(request):
            raise OmnigentError("Only a person can answer an Inbox item", code=ErrorCode.FORBIDDEN)
        item = (
            await asyncio.to_thread(store.get, item_id, owner)
            if _ITEM_ID.fullmatch(item_id)
            else None
        )
        if (
            item is None
            or normalize_uuid(item.source_session_id) != normalize_uuid(session_id)
            or (item.kind != "decision" and not decisions_enabled())
        ):
            raise OmnigentError("Inbox item not found", code=ErrorCode.NOT_FOUND)
        await require_access(user_id, session_id, LEVEL_EDIT, permission_store, conversation_store)
        text, kept = _answer_text(item, body)
        if item.status in ("done", "dismissed"):
            raise OmnigentError("This item is already closed", code=ErrorCode.CONFLICT)
        delivery: Literal["sent", "saved", "unsent"] = "unsent"
        got = text
        try:
            delivery, got = await _send_to_source(
                request.app, conversation_store, item, text, user_id
            )
        except OmnigentError as exc:
            # A dismissal closes the item even if its session can't hear of it.
            if kept is not None or exc.code == ErrorCode.WRONG_REPLICA:
                raise
        if got != text:
            unanswered = got.startswith("[The user dismissed ")
            kept = None if unanswered else got.partition("\n")[2][:MAX_FEEDBACK_CHARS]
        resolution = "answered" if kept is not None else "not_now"
        closed = await asyncio.to_thread(
            lambda: store.update(
                item.id,
                owner,
                status="done" if kept is not None else "dismissed",
                resolution=resolution,
                feedback_text=kept,
                now=int(time.time()),
            )
        )
        if closed is None:
            raise OmnigentError("Inbox item not found", code=ErrorCode.NOT_FOUND)
        _log_item_update(closed, "answer", resolution)
        if got != text:
            raise OmnigentError("This item was already answered", code=ErrorCode.CONFLICT)
        unread = await asyncio.to_thread(
            lambda: store.count_unread(owner, limit=UNREAD_COUNT_LIMIT)
        )
        return {
            **_item_json(closed),
            "delivery": delivery,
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
            _log_item_update(
                item, "patch", body.resolution or f"mark_{body.status}", body.resolution_action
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
