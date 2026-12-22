"""Elicitation routes: resolve and get elicitations."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)

from omnigent.runner.routing import RunnerRouter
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
)
from omnigent.server.routes._sessions.orchestration import (
    _resolve_elicitation,
)
from omnigent.server.schemas import (
    ElicitationResult,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.permission_store import PermissionStore

if TYPE_CHECKING:
    from omnigent.entities import Agent

# Level needed to view or answer an elicitation. Elicitations carry
# collaborative prompts (``AskUserQuestion``, plan review, MCP forms) as
# well as policy ASK gates, and the in-band ``approval`` session event
# resolves the same elicitations at the events route's edit bar — so the
# two paths must stay at the same level. Raising it to owner is a product
# decision that needs a "waiting for the owner" UI state first.
ELICITATION_RESOLVE_LEVEL: int = LEVEL_EDIT
CHILD_QUESTION_ANSWER_MAX_BYTES = 32 * 1024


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
    ) -> dict[str, bool]:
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
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        _resolve_data = {"elicitation_id": elicitation_id, **body.model_dump(exclude_none=True)}
        await _resolve_elicitation(
            session_id,
            _resolve_data,
            runner_router,
            conversation_store,
            resolved_by=_attribution_user(user_id),
        )
        # Apply any policy writes deferred by the relay tool-call ASK gate
        # (e.g. a cost-budget checkpoint) now that the verdict is in.
        await _apply_pending_policy_ask_writes(
            session_id, conv, conversation_store, agent_store, _resolve_data
        )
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
        agents_by_id: dict[str, Agent] | None = None
        if child is not None and runner_router is not None and child.runner_id:
            from omnigent.host.frames import CAP_MCP_REGISTRY
            from omnigent.mcp_selection import MCP_SELECTION_PREFIX

            authorized_child = child
            child_runner_id = child.runner_id

            def runtime_selection_labels() -> tuple[dict[str, str], dict[str, Agent] | None]:
                if runner_router.runner_has_capability(child_runner_id, CAP_MCP_REGISTRY):
                    return {}, None
                from omnigent.runtime import get_agent_cache
                from omnigent.server.runtime_compatibility import registry_services

                registry = getattr(request.app.state, "mcp_registry", None)
                services = set(registry.services) if registry is not None else set()
                agents = (
                    agent_store.get_many([authorized_child.agent_id])
                    if authorized_child.agent_id
                    else {}
                )
                agent = (
                    agents.get(authorized_child.agent_id) if authorized_child.agent_id else None
                )
                if agent is not None:
                    spec = get_agent_cache().load_spec(
                        agent.id, agent.bundle_location, expand_env=agent.operator_authored
                    )
                    services.update(registry_services(spec))
                keys = tuple(MCP_SELECTION_PREFIX + service for service in sorted(services))
                labels = conversation_store.get_labels(authorized_child.id, keys) if keys else {}
                return labels, agents

            selection_labels, agents_by_id = await asyncio.to_thread(runtime_selection_labels)
            child = replace(
                authorized_child,
                labels={
                    **authorized_child.labels,
                    **selection_labels,
                },
            )
            family = (child, parent)
        return await answer_child_question(
            caller,
            body,
            conversation_store,
            runner_router,
            family=family,
            agents_by_id=agents_by_id,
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
