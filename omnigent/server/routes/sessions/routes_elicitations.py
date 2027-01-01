"""Elicitation routes: resolve, get, list and bulk-answer elicitations."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from itertools import islice
from typing import Any, Literal

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
)
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError
from starlette.responses import JSONResponse

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.runner.routing import ROUTING_LABEL_KEYS, RunnerRouter
from omnigent.runtime import (
    pending_elicitations,
)
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    AuthProvider,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.preference_requests import read_preference_payload
from omnigent.server.routes._auth_helpers import (
    attribution_user as _attribution_user,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._sessions.common import (
    _logger,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _apply_pending_policy_ask_writes,
    _pending_descendant_session_ids,
)
from omnigent.server.routes._sessions.orchestration import (
    _resolve_elicitation,
)
from omnigent.server.routes.sessions.routes_events import _raise_if_runner_on_another_replica
from omnigent.server.schemas import (
    ElicitationResult,
)
from omnigent.server.session_live_state import settle_pending_count_writes
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import parse_uuid

# Level needed to view or answer an elicitation. Elicitations carry
# collaborative prompts (``AskUserQuestion``, plan review, MCP forms) as
# well as policy ASK gates, and the in-band ``approval`` session event
# resolves the same elicitations at the events route's edit bar — so the
# two paths must stay at the same level. Raising it to owner is a product
# decision that needs a "waiting for the owner" UI state first.
ELICITATION_RESOLVE_LEVEL: int = LEVEL_EDIT
CHILD_QUESTION_ANSWER_MAX_BYTES = 32 * 1024


# Upper bound on one bulk answer, so a single request cannot hold a worker
# for an unbounded number of sequential verdict deliveries.
BULK_ANSWER_MAX_ITEMS = 100
# Upper bound on one bulk answer's body, enforced while it streams in, so an
# oversized batch is refused before the event loop decodes it.
BULK_ANSWER_MAX_BYTES = 256 * 1024
# Default and largest page of the pending-prompt feed.
PENDING_FEED_DEFAULT_LIMIT = 100
PENDING_FEED_MAX_LIMIT = 500
# Most other pending sessions one feed request tests for descent, so the
# ancestry reads stay bounded (and each batch's key list within 500) however
# many sessions in the tree have prompts. Later ones are reached by cursor.
PENDING_FEED_MAX_CANDIDATES = 500
# Deepest sub-agent path one request walks, so a request makes at most this
# many ancestry reads; a deeper descendant is left out.
PENDING_FEED_MAX_LEVELS = 32
# Bounds on each prompt's summary, and on a page's total encoded summaries, so
# the response the event loop serializes stays small; a full page continues by
# cursor.
PENDING_FEED_PROMPT_MAX_CHARS = 1000
PENDING_FEED_FIELDS_MAX = 16
PENDING_FEED_FIELD_MAX_CHARS = 100
PENDING_FEED_PAGE_MAX_CHARS = 256 * 1024
PENDING_FEED_QUESTIONS_MAX = 4
PENDING_FEED_OPTIONS_MAX = 8

AnswerOutcome = Literal["answered", "already_answered", "resolved", "not_pending"]


async def answer_pending_elicitation(
    session_id: str,
    elicitation_id: str,
    answer: ElicitationResult,
    *,
    user_id: str | None,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None,
    permission_store: PermissionStore | None,
    require_pending: bool = False,
) -> AnswerOutcome:
    """
    Answer one pending elicitation on behalf of *user_id*.

    Shared by the single-answer route, the bulk-answer route and in-process
    callers, so every path applies the same access level, ownership check and
    deferred policy writes.

    :param session_id: Session that owns the prompt, e.g. ``"conv_abc123"``.
    :param elicitation_id: The prompt's id, e.g. ``"elicit_abc123"``.
    :param answer: The MCP-shaped verdict.
    :param user_id: The answering user, checked for
        :data:`ELICITATION_RESOLVE_LEVEL` on *session_id*.
    :param require_pending: Only answer when this server's pending index holds
        the prompt for *session_id*; otherwise return ``"not_pending"`` without
        attempting delivery. The single-answer route leaves it off to keep
        forwarding verdicts for prompts parked elsewhere.
    :returns: ``"answered"`` when the verdict was accepted and handed to the
        session's delivery path, the same acknowledgement the single-answer
        route gives (it does not confirm that the runner applied it);
        ``"already_answered"`` when another answer is in flight;
        ``"resolved"`` when the resolver found the prompt already settled; and
        ``"not_pending"`` when *require_pending* is set and this server holds
        no such pending prompt.
    :raises OmnigentError: When the caller lacks access or the session is missing.
    """
    return await _answer_pending_elicitation(
        session_id,
        elicitation_id,
        answer,
        user_id=user_id,
        conversation_store=conversation_store,
        agent_store=agent_store,
        runner_router=runner_router,
        permission_store=permission_store,
        require_pending=require_pending,
        rows=None,
    )


async def _answer_pending_elicitation(
    session_id: str,
    elicitation_id: str,
    answer: ElicitationResult,
    *,
    user_id: str | None,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None,
    permission_store: PermissionStore | None,
    require_pending: bool,
    rows: dict[str, Conversation | None] | None,
) -> AnswerOutcome:
    """
    :func:`answer_pending_elicitation`, reusing rows a bulk request already read.

    :param rows: Full-label conversation rows read by this request, reused and
        extended. Access grants are still read for every verdict.
    """
    access = await _require_access_and_level(
        user_id,
        session_id,
        ELICITATION_RESOLVE_LEVEL,
        permission_store,
        conversation_store,
        loaded=rows.get(session_id) if rows is not None else None,
        ancestry=rows,
    )
    conv = access.conversation
    if conv is None:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if rows is not None:
            rows[session_id] = conv
    # identity_for copies nothing, and the index lock is taken off the event loop.
    if require_pending and (
        await asyncio.to_thread(pending_elicitations.identity_for, session_id, elicitation_id)
        is None
    ):
        return "not_pending"
    data = {"elicitation_id": elicitation_id, **answer.model_dump(exclude_none=True)}
    resolution = await _resolve_elicitation(
        session_id,
        data,
        runner_router,
        conversation_store,
        resolved_by=_attribution_user(user_id),
    )
    if resolution == "in_flight":
        return "already_answered"
    if resolution in ("stale", "expired"):
        return "resolved"
    await settle_pending_count_writes()
    # Apply any policy writes deferred by the relay tool-call ASK gate
    # (e.g. a cost-budget checkpoint) now that the verdict is in.
    await _apply_pending_policy_ask_writes(session_id, conv, conversation_store, agent_store, data)
    if rows is not None:
        # The verdict may have written this session's labels; a later verdict rereads it.
        rows.pop(session_id, None)
    return "answered"


class PendingElicitationItem(BaseModel):
    """
    One pending prompt, reported against the session that owns it.

    ``summary`` is bounded; the full prompt is in the owning session's
    ``GET /v1/sessions/{session_id}`` snapshot.
    """

    session_id: str
    elicitation_id: str
    summary: dict[str, Any]


class PendingElicitationList(BaseModel):
    """One page of pending prompts for a session and, optionally, its sub-agent descendants."""

    data: list[PendingElicitationItem]
    has_more: bool = False
    next_cursor: str | None = None


def _bounded_text(value: object, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _prompt_summary(event: dict[str, Any]) -> dict[str, Any]:
    """
    A bounded summary of one stored prompt event.

    Shaped like :func:`pending_elicitations.project_for_peek`'s item, but every
    list is cut while it is read, so a huge form or question costs no more than
    a small one.
    """
    params = event.get("params")
    params = params if isinstance(params, dict) else {}
    summary: dict[str, Any] = {
        "type": "pending_elicitation",
        "elicitation_id": event.get("elicitation_id"),
        "prompt": _bounded_text(params.get("message"), PENDING_FEED_PROMPT_MAX_CHARS),
    }
    schema = params.get("requestedSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(properties, dict) and properties:
        summary["fields"] = [
            str(name)[:PENDING_FEED_FIELD_MAX_CHARS]
            for name in islice(properties, PENDING_FEED_FIELDS_MAX)
        ]
    ask = params.get("ask_user_question")
    questions = ask.get("questions") if isinstance(ask, dict) else None
    preview = params.get("content_preview")
    if isinstance(questions, list):
        summary["questions"] = [
            {
                "question": question["question"][:PENDING_FEED_PROMPT_MAX_CHARS],
                "options": _option_labels(question.get("options")),
            }
            for question in questions[:PENDING_FEED_QUESTIONS_MAX]
            if isinstance(question, dict) and isinstance(question.get("question"), str)
        ]
    elif isinstance(preview, str) and preview:
        summary["preview"] = preview[:PENDING_FEED_PROMPT_MAX_CHARS]
    return summary


def _option_labels(options: object) -> list[str]:
    """A question's first option labels; only that many options are examined."""
    if not isinstance(options, list):
        return []
    labels = (
        option.get("label")
        for option in options[:PENDING_FEED_OPTIONS_MAX]
        if isinstance(option, dict)
    )
    return [label[:PENDING_FEED_FIELD_MAX_CHARS] for label in labels if isinstance(label, str)]


def _read_session_row(
    conversation_store: ConversationStore, session_id: str, label_keys: tuple[str, ...] | None
) -> Conversation | None:
    if label_keys is None:
        return conversation_store.get_conversation(session_id)
    return conversation_store.get_conversation(session_id, label_keys=label_keys)


def _encode_feed_cursor(session_id: str, elicitation_id: str | None) -> str:
    raw = json.dumps([session_id, elicitation_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_feed_cursor(cursor: str) -> tuple[str, str | None]:
    """Decode a feed cursor; raises a 400 for anything the feed didn't hand out."""
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError) as exc:
        raise OmnigentError("Invalid cursor", code=ErrorCode.INVALID_INPUT) from exc
    if (
        not isinstance(decoded, list)
        or len(decoded) != 2
        or not isinstance(decoded[0], str)
        or not (decoded[1] is None or isinstance(decoded[1], str))
    ):
        raise OmnigentError("Invalid cursor", code=ErrorCode.INVALID_INPUT)
    return decoded[0], decoded[1]


def _collect_pending_prompts(
    conversation_store: ConversationStore,
    conv: Conversation,
    *,
    descendants: bool,
    limit: int,
    cursor: tuple[str, str | None] | None,
) -> tuple[list[PendingElicitationItem], tuple[str, str | None] | None]:
    """
    Collect one page of pending prompts; blocking, so run it in a worker thread.

    The session's own prompts come first, then its descendants' in session id
    order. Each request reads at most *limit* prompts, returns at most
    :data:`PENDING_FEED_PAGE_MAX_CHARS` of encoded summaries (always at least
    one), tests at most :data:`PENDING_FEED_MAX_CANDIDATES` sessions of the
    tree for descent, and makes at most :data:`PENDING_FEED_MAX_LEVELS`
    ancestry reads, so its work never grows with the tree's or the replica's
    size.

    :param cursor: Where the previous page stopped: ``(session_id, prompt_id)``
        to resume inside that session, ``(session_id, None)`` to resume after
        it in the tree, ``("", None)`` to start the descendants, or ``None``
        to start.
    :returns: Up to *limit* items, and the cursor for the next page, or
        ``None`` when nothing was left out.
    """
    items: list[PendingElicitationItem] = []
    used_chars = 0

    def take(session_id: str, after: str | None) -> bool:
        """Add *session_id*'s prompts after *after*; whether the page filled first."""
        nonlocal used_chars
        events, more = pending_elicitations.owned_prompt_page(
            session_id, after=after, limit=limit - len(items)
        )
        for event in events:
            summary = _prompt_summary(event)
            size = len(json.dumps(summary, default=str))
            if items and used_chars + size > PENDING_FEED_PAGE_MAX_CHARS:
                return True
            used_chars += size
            items.append(
                PendingElicitationItem(
                    session_id=session_id,
                    elicitation_id=event["elicitation_id"],
                    summary=summary,
                )
            )
        return more

    def resume_after_last() -> tuple[str, str | None]:
        # Resuming inside the last item's session also reaches the sessions after it.
        return items[-1].session_id, items[-1].elicitation_id

    resume_session: str | None
    resume_session, resume_prompt = cursor if cursor is not None else (None, None)
    if resume_session is None or (resume_session == conv.id and resume_prompt is not None):
        if take(conv.id, resume_prompt):
            return items, resume_after_last()
        resume_session, resume_prompt = None, None
    elif resume_session == "":
        resume_session = None
    if not descendants:
        return items, None
    if len(items) >= limit:
        return items, ("", None)

    page, more_sessions = pending_elicitations.tree_session_page(
        conv.root_conversation_id,
        start=resume_session,
        inclusive=resume_prompt is not None,
        limit=PENDING_FEED_MAX_CANDIDATES,
    )
    candidates = [session_id for session_id in page if session_id != conv.id]
    below = set(
        _pending_descendant_session_ids(
            conversation_store, conv, candidates, max_levels=PENDING_FEED_MAX_LEVELS
        )
    )
    for session_id in candidates:
        if session_id not in below:
            continue
        after = resume_prompt if session_id == resume_session else None
        if take(session_id, after):
            return items, resume_after_last()
        if len(items) >= limit:
            return items, (session_id, None)
    if more_sessions and page:
        # Rejected sessions are passed over too, so no window can stall the feed.
        return items, (page[-1], None)
    return items, None


class BulkAnswerItem(ElicitationResult):
    """One verdict in a bulk answer, addressed to the prompt's own session."""

    session_id: str
    elicitation_id: str


class BulkAnswerRequest(BaseModel):
    """Verdicts to deliver, each authorized on its own session."""

    answers: list[BulkAnswerItem] = Field(min_length=1, max_length=BULK_ANSWER_MAX_ITEMS)


class BulkAnswerResult(BaseModel):
    """What happened to one verdict in a bulk answer."""

    session_id: str
    elicitation_id: str
    status: Literal["answered", "already_answered", "resolved", "not_pending", "error"]
    error_code: str | None = None
    message: str | None = None
    retryable: bool | None = None
    host_id: str | None = None


class BulkAnswerResponse(BaseModel):
    """Per-verdict results, in request order."""

    results: list[BulkAnswerResult]


def register_elicitations_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the elicitations routes on router."""

    @router.post(
        "/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        # response_model=None: the body is a small acknowledgement
        # dict, not a domain model.
        response_model=None,
    )
    async def resolve_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
        body: ElicitationResult,
    ) -> dict[str, bool] | JSONResponse:
        """
        Resolve an outstanding elicitation by its URL (URL-based
        elicitation).

        The dedicated, RESTful counterpart to delivering a verdict
        via the ``type == "approval"`` event on
        ``POST /v1/sessions/{id}/events``. An elicitation request
        published in ``mode == "url"`` carries this endpoint's path
        as its ``params.url``; the client hits it directly with the
        MCP :class:`ElicitationResult` body instead of POSTing a
        generic approval event. The verdict routes through the
        shared :func:`_resolve_elicitation`, so resolution semantics
        are identical to the event path.

        The ``elicitation_id`` is taken from the URL rather than the
        body, so the unguessable id (``secrets.token_hex(16)``) is
        the capability scoping the resolution — combined with the
        :data:`ELICITATION_RESOLVE_LEVEL` gate below (edit, not owner:
        any collaborator who can drive the agent may answer it) and
        the server-side ownership check inside
        :func:`_resolve_elicitation`.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation to
            resolve, e.g. ``"elicit_abc123"``. Taken from the URL
            path, not the body.
        :param body: The MCP-shaped verdict — ``action``
            (``"accept"`` / ``"decline"`` / ``"cancel"``) plus
            optional form ``content``.
        :returns: ``{"queued": False}`` — resolution is synchronous
            and persists no conversation item.
        :raises OmnigentError: 404 if no session exists.
        """
        outcome = await answer_pending_elicitation(
            session_id,
            elicitation_id,
            body,
            user_id=_get_user_id(request, auth_provider),
            conversation_store=conversation_store,
            agent_store=agent_store,
            runner_router=runner_router,
            permission_store=permission_store,
        )
        if outcome == "already_answered":
            return {"queued": False, "already_answered": True}
        return {"queued": False}

    @router.post("/sessions/{session_id}/child-question-answer", include_in_schema=False)
    async def answer_child_question_route(request: Request, session_id: str) -> dict[str, Any]:
        from omnigent.errors import ErrorCode, OmnigentError
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.child_questions import (
            answer_child_question,
            child_questions_enabled,
            disable_child_question,
        )
        from omnigent.server.routes._agent_origin import require_agent_origin

        user_id = _get_user_id(request, auth_provider)
        if auth_provider is not None and user_id is None:
            raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
        caller = await asyncio.to_thread(
            require_agent_origin,
            request,
            action="Child question answers",
            owner=user_id or RESERVED_USER_LOCAL,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=True,
        )
        if caller is None or caller != session_id:
            raise OmnigentError("The caller must be the parent session.", code=ErrorCode.FORBIDDEN)
        from omnigent.server.routes._agent_origin import AgentOrigin

        origin = request.state.verified_agent_origin
        parent = origin.source if isinstance(origin, AgentOrigin) else None
        if parent is None:
            raise OmnigentError("The source session is unavailable.", code=ErrorCode.FORBIDDEN)
        payload = await read_preference_payload(
            request, CHILD_QUESTION_ANSWER_MAX_BYTES, action="Child question answer"
        )
        try:
            body = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, "Invalid child question answer") from exc
        if not isinstance(body, dict):
            raise HTTPException(422, "Invalid child question answer")
        family = None
        child = None
        child_id = body.get("conversation_id")
        if isinstance(child_id, str):
            access = await _require_access_and_level(
                user_id,
                child_id,
                ELICITATION_RESOLVE_LEVEL,
                permission_store,
                conversation_store,
                label_keys=(),
                ancestry={parent.id: parent},
            )
            child = access.conversation
            if child is None:
                child = await asyncio.to_thread(
                    conversation_store.get_conversation, child_id, label_keys=()
                )
            if (
                child is None
                or child.parent_conversation_id != caller
                or child.root_conversation_id != parent.root_conversation_id
            ):
                raise OmnigentError(
                    "The caller must be the child's direct parent.", code=ErrorCode.FORBIDDEN
                )
            family = (child, parent)
        if not child_questions_enabled():
            return await disable_child_question(body)
        return await answer_child_question(
            caller,
            body,
            conversation_store,
            runner_router,
            family=family,
        )

    @router.get(
        "/sessions/{session_id}/elicitations/{elicitation_id}",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def get_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
    ) -> dict[str, Any]:
        """
        Return the state of a pending elicitation as JSON.

        Used by the frontend's standalone approval page
        (``/approve/:sessionId/:elicitationId``) to fetch the
        elicitation prompt and render approve/reject controls.
        The payload is read from the in-memory
        :mod:`omnigent.runtime.pending_elicitations` index — no
        database persistence required.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation,
            e.g. ``"elicit_abc123"``.
        :returns: JSON with ``status`` (``"pending"`` or
            ``"resolved"``), and when pending: ``message``,
            ``phase``, ``policy_name``, ``content_preview``. Native requests
            may include ``resolution`` (``"unanswered"`` or ``"confirmed"``)
            after clearing; absence alone does not prove native confirmation.
        :raises OmnigentError: 404 if the session does not exist.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        if access.conversation is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()

        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None:
            resolution = pending_elicitations.native_resolution_for(session_id, elicitation_id)
            return {"status": "resolved", **({"resolution": resolution} if resolution else {})}

        _conv_id, event = found
        params_value = event.get("params")
        params = params_value if isinstance(params_value, dict) else {}
        if params.get("target_session_id") not in (None, session_id):
            return {"status": "resolved"}
        return {
            "status": "pending",
            "message": params.get("message", "Approval required"),
            "phase": params.get("phase", ""),
            "policy_name": params.get("policy_name", ""),
            "content_preview": params.get("content_preview", ""),
            **{
                key: params[key]
                for key in ("native_delivery", "permission_directories", "file_edit")
                if key in params
            },
        }

    def _tree_feed_enabled(request: Request) -> bool:
        return request.app.state.feature_flags.enabled(Feature.PENDING_PROMPT_TREE_FEED)

    async def _answerable_session(
        request: Request,
        session_id: str,
        *,
        label_keys: tuple[str, ...] | None = ROUTING_LABEL_KEYS,
        ancestry: dict[str, Conversation | None] | None = None,
    ) -> Conversation:
        """
        The addressed session, once the caller may answer it and its prompts are held here.

        :param label_keys: Labels to read; ``None`` reads every label.
        :param ancestry: Rows to reuse and fill, read with *label_keys*.
        """
        user_id = _get_user_id(request, auth_provider)
        if ancestry is None:
            ancestry = {}
        access = await _require_access_and_level(
            user_id,
            session_id,
            ELICITATION_RESOLVE_LEVEL,
            permission_store,
            conversation_store,
            label_keys=label_keys,
            ancestry=ancestry,
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(
                _read_session_row, conversation_store, session_id, label_keys
            )
            if conv is None:
                raise _session_not_found()
            ancestry[conv.id] = conv
        # This server's index is only authoritative where the session's runner
        # tunnels in, so send the caller to that replica before reading it. The
        # routing walk reuses the ancestors the access walk read.
        await _raise_if_runner_on_another_replica(
            conv,
            request.app.state,
            conversation_store,
            label_keys=label_keys,
            ancestry=ancestry,
        )
        return conv

    @router.get(
        "/sessions/{session_id}/pending-elicitations",
        include_in_schema=False,
        response_model=PendingElicitationList,
    )
    async def list_pending_elicitations(
        request: Request,
        session_id: str,
        descendants: bool = False,
        limit: int = Query(PENDING_FEED_DEFAULT_LIMIT, ge=1, le=PENDING_FEED_MAX_LIMIT),
        # Listed ids are at most FEED_PROMPT_ID_MAX_CHARS JSON-encoded, so every
        # cursor the feed hands out fits well within this.
        cursor: str | None = Query(None, max_length=4096),
    ) -> PendingElicitationList:
        """
        List a session's pending prompts without reading the whole session.

        The feed reads this server's pending-prompt index, so a descendant
        whose prompts are held by another server is answered through its own
        session, and descendants more than :data:`PENDING_FEED_MAX_LEVELS`
        levels below are left out.

        :param session_id: Session to list, e.g. ``"conv_abc123"``.
        :param descendants: Also include prompts parked in the session's
            sub-agent descendants. Needs the ``pending_prompt_tree_feed``
            feature.
        :param limit: Most prompts to return.
        :param cursor: ``next_cursor`` from the previous page, to continue it.
            A page can be short, even empty, while ``has_more`` is true.
        :returns: One bounded item per prompt, with ``session_id`` naming the
            session that owns it (the one to answer it on).
        :raises OmnigentError: 404 if the session does not exist or
            *descendants* is asked for while the feature is off; 400 for a
            cursor the feed didn't hand out.
        """
        if descendants and not _tree_feed_enabled(request):
            raise OmnigentError(
                "The descendant prompt feed isn't enabled", code=ErrorCode.NOT_FOUND
            )
        position = _decode_feed_cursor(cursor) if cursor is not None else None
        conv = await _answerable_session(request, session_id)
        items, next_position = await asyncio.to_thread(
            _collect_pending_prompts,
            conversation_store,
            conv,
            descendants=descendants,
            limit=limit,
            cursor=position,
        )
        return PendingElicitationList(
            data=items,
            has_more=next_position is not None,
            next_cursor=_encode_feed_cursor(*next_position) if next_position else None,
        )

    @router.post(
        "/sessions/{session_id}/pending-elicitations/answers",
        include_in_schema=False,
        response_model=BulkAnswerResponse,
    )
    async def answer_pending_elicitations(request: Request, session_id: str) -> BulkAnswerResponse:
        """
        Answer several of a session tree's pending prompts, each as if answered on its own.

        The request is addressed to one session, so it reaches the server that
        holds that session's prompts, the same one its feed is read from. Each
        verdict must name that session or, with the ``pending_prompt_tree_feed``
        feature, one of its sub-agent descendants. Every verdict is also
        authorized on the session that owns its prompt at
        :data:`ELICITATION_RESOLVE_LEVEL`, so a bulk answer can never reach a
        prompt the caller could not answer one at a time. A prompt this server
        doesn't hold reports ``"not_pending"`` without delivery. A refused or
        failed verdict is reported in its result and does not stop the others.

        The body is a :class:`BulkAnswerRequest` of at most
        :data:`BULK_ANSWER_MAX_ITEMS` verdicts and :data:`BULK_ANSWER_MAX_BYTES`,
        read with that bound before it is decoded.

        :param session_id: Session whose tree the prompts belong to.
        :returns: One result per verdict, in request order.
        :raises HTTPException: 413 when the body is too large.
        :raises WrongReplicaError: When the session's runner is on another
            replica, before any verdict is delivered.
        """
        user_id = _get_user_id(request, auth_provider)
        payload = await read_preference_payload(
            request, BULK_ANSWER_MAX_BYTES, action="Bulk answer"
        )
        try:
            body = BulkAnswerRequest.model_validate_json(payload)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
        # Full-label rows (policy writes need every label) shared by the access,
        # routing and verdict reads of this request, so each is read once.
        rows: dict[str, Conversation | None] = {}
        conv = await _answerable_session(request, session_id, label_keys=None, ancestry=rows)
        # A malformed id can't be a descendant; leaving it out of the ancestry
        # read lets it fail on its own verdict instead of failing the batch.
        others = sorted(
            {item.session_id for item in body.answers if parse_uuid(item.session_id)}
            - {session_id, conv.id}
        )
        in_tree: set[str] = set()
        if others and _tree_feed_enabled(request):
            in_tree = set(
                await asyncio.to_thread(
                    _pending_descendant_session_ids,
                    conversation_store,
                    conv,
                    others,
                    max_levels=PENDING_FEED_MAX_LEVELS,
                    # At most one row per verdict, read once for the verdicts too.
                    label_keys=None,
                    ancestry=rows,
                )
            )
        results = []
        for item in body.answers:
            if item.session_id not in (session_id, conv.id) and item.session_id not in in_tree:
                results.append(
                    BulkAnswerResult(
                        session_id=item.session_id,
                        elicitation_id=item.elicitation_id,
                        status="error",
                        error_code=ErrorCode.NOT_FOUND,
                        message="That prompt's session isn't in this session's tree",
                    )
                )
                continue
            answer = ElicitationResult.model_validate(
                item.model_dump(include={"action", "content", "meta"}, by_alias=True)
            )
            try:
                outcome = await _answer_pending_elicitation(
                    item.session_id,
                    item.elicitation_id,
                    answer,
                    user_id=user_id,
                    conversation_store=conversation_store,
                    agent_store=agent_store,
                    runner_router=runner_router,
                    permission_store=permission_store,
                    require_pending=True,
                    rows=rows,
                )
            except OmnigentError as exc:
                results.append(
                    BulkAnswerResult(
                        session_id=item.session_id,
                        elicitation_id=item.elicitation_id,
                        status="error",
                        error_code=exc.code,
                        message=exc.message,
                        retryable=(
                            exc.fields["retryable"]
                            if isinstance(exc.fields.get("retryable"), bool)
                            else (True if exc.code == ErrorCode.WRONG_REPLICA else None)
                        ),
                        host_id=exc.host_id if isinstance(exc, WrongReplicaError) else None,
                    )
                )
                continue
            except Exception:
                # Earlier verdicts were already delivered, so one unexpected
                # failure must be reported in place, not turned into a 500.
                _logger.exception(
                    "Bulk answer failed for %s/%s", item.session_id, item.elicitation_id
                )
                results.append(
                    BulkAnswerResult(
                        session_id=item.session_id,
                        elicitation_id=item.elicitation_id,
                        status="error",
                        error_code=ErrorCode.INTERNAL_ERROR,
                        message="The answer could not be delivered",
                    )
                )
                continue
            results.append(
                BulkAnswerResult(
                    session_id=item.session_id,
                    elicitation_id=item.elicitation_id,
                    status=outcome,
                )
            )
        return BulkAnswerResponse(results=results)
