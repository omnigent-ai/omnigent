"""Router-authorized, one-shot answers using the UI's server resolver."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from fastapi import Request

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Conversation, NewConversationItem, Project, ResourceEventData
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.access import FactoryCaller, agent_caller
from omnigent.factory.identity_store import ProjectIdentity
from omnigent.factory.project_settings import factory_enabled
from omnigent.factory.router_source import require_router_binding, require_router_source
from omnigent.factory.runtime import (
    COORDINATION_LABEL_KEYS,
    LIVE_IDENTITY_LABEL_KEYS,
    FactoryRuntime,
)
from omnigent.factory.session_control import session_in_project
from omnigent.inner._subprocess_lifecycle import await_joined, to_thread_joined
from omnigent.planes.api import (
    SessionPromptAnswer,
    SessionPromptAnswerReply,
    SessionPromptAnswerRequest,
)
from omnigent.runner.routing import ROUTING_LABEL_KEYS, routing_host_session
from omnigent.runtime import pending_elicitations
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.factory_turn_cap import effective_level_cap
from omnigent.server.schemas import ElicitationResult
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.tools._elicitation_schema import (
    has_codex_approval_metadata,
    schema_requires_fields,
    validate_content_against_schema,
)

_PERSISTENCE_FIELDS = frozenset(
    {
        "_meta",
        "remember",
        "allow_auto_mode",
        "allow_all_edits",
        "allow_directories",
        "execpolicy_amendment",
        "amendments",
        "permission_updates",
        "updatedPermissions",
    }
)
_ANSWER_AUTHORIZATION_LABEL_KEYS = tuple(
    sorted(
        {
            *LIVE_IDENTITY_LABEL_KEYS,
            *COORDINATION_LABEL_KEYS,
            *ROUTING_LABEL_KEYS,
            TURN_LEVEL_CAP_LABEL,
            FORWARDED_INPUT_CAP_LABEL,
        }
    )
)
_logger = logging.getLogger(__name__)


def _refusal(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


class _DeliveryRefusal(Exception):
    def __init__(self, outcome: Literal["not_delivered", "unsupported"]) -> None:
        self.reply = SessionPromptAnswerReply(outcome=outcome)


def _check_deadline(deadline: float) -> None:
    if time.time() >= deadline:
        raise _DeliveryRefusal("not_delivered")


def _route(
    app: Any,
    target: Conversation,
    ancestry: dict[str, Conversation | None],
    answer: SessionPromptAnswer,
    *,
    runtime_check: bool = False,
) -> httpx.AsyncClient | None:
    from omnigent.server._elicitation_registry import (
        _harness_elicitation_owners,
        _harness_elicitation_registry,
    )

    if (
        _harness_elicitation_owners.get(answer.elicitation_id) == target.id
        and _harness_elicitation_registry.get(answer.elicitation_id) is not None
    ):
        return None
    router = app.state.runner_router
    if router is None:
        raise _DeliveryRefusal("not_delivered")
    try:
        routed = router.client_for_session_control(
            target.id, conversation=target, label_keys=ROUTING_LABEL_KEYS, ancestry=ancestry
        )
        if runtime_check:
            router.require_runtime_support(target)
        return routed.client
    except OmnigentError as exc:
        if exc.code != ErrorCode.RUNNER_UNAVAILABLE:
            raise
        raise _DeliveryRefusal("not_delivered") from exc
    return None


def prompt_answer_kind(params: dict[str, Any]) -> Literal["question", "unsupported"]:
    """Allow only known plain questions; denials do not depend on this kind."""
    pi = params.get("pi_extension_ui")
    if (
        params.get("mode") != "form"
        or not isinstance(params.get("ask_user_question"), dict)
        or params.get("exit_plan_mode") is not None
        or params.get("tool_name") == "ExitPlanMode"
        or has_codex_approval_metadata(params)
        # Older extensions send trust selections without provenance.
        or (isinstance(pi, dict) and pi.get("method") in {"confirm", "select"})
    ):
        return "unsupported"
    phase = params.get("phase")
    if phase == "pre_tool_use":
        if params.get("tool_name") == "AskUserQuestion" or (
            params.get("tool_name") is None
            and params.get("policy_name")
            in {
                "cursor_native_permission",
                "opencode_native_question",
                "devin_native_ask_question",
            }
        ):
            return "question"
    elif phase in {"codex_request_user_input", "agy_ask_question"} or (
        phase == "pi_extension_ui"
        and isinstance(pi, dict)
        and pi.get("method") in {"input", "editor"}
    ):
        return "question"
    return "unsupported"


def _schema_validation_is_bounded(schema: dict[str, Any], content: dict[str, Any]) -> bool:
    """Bound traversal and comparison work before the synchronous form validator runs."""
    remaining_nodes, remaining_text = 2048, 65536
    branches = enum_members = 0
    answer_weight = 1 + sum(
        len(value) if isinstance(value, list) else 1 for value in content.values()
    )
    pending: list[tuple[Any, int]] = [(schema, 0)]
    while pending:
        current, depth = pending.pop()
        remaining_nodes -= 1
        if remaining_nodes < 0 or depth > 16:
            return False
        if isinstance(current, dict):
            if len(current) * 2 + len(pending) > remaining_nodes:
                return False
            for key, value in current.items():
                if not isinstance(key, str):
                    return False
                if key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
                    branches += len(value)
                if key in ("enum", "oneOf") and isinstance(value, list):
                    enum_members += len(value)
                if branches > 64 or answer_weight * (1 + branches + enum_members) > 16384:
                    return False
                pending.extend(((key, depth + 1), (value, depth + 1)))
        elif isinstance(current, list):
            if len(current) + len(pending) > remaining_nodes:
                return False
            pending.extend((value, depth + 1) for value in current)
        elif isinstance(current, str):
            remaining_text -= len(current)
            if remaining_text < 0:
                return False
    return answer_weight * (1 + branches + enum_members) <= 16384


def _verdict(answer: SessionPromptAnswer, params: dict[str, Any]) -> ElicitationResult:
    if params.get("policy_name") == "claude_sdk_permission" or answer.elicitation_id.startswith(
        "elicit_claude_mcp_"
    ):
        raise _refusal("This SDK prompt cannot be delivered by the router; hand it to a person")
    if answer.action != "accept":
        return ElicitationResult(action=answer.action)
    kind = prompt_answer_kind(params)
    if kind == "unsupported":
        raise _refusal("This prompt cannot be accepted by the router; answer it in person")
    content = {k: v for k, v in (answer.content or {}).items() if k not in _PERSISTENCE_FIELDS}
    schema = params.get("requestedSchema")
    if isinstance(schema, dict):
        if not _schema_validation_is_bounded(schema, content):
            raise _refusal(
                "Question schema exceeds the router validation budget; answer it in person"
            )
        valid = validate_content_against_schema(content, schema)
        if (content and valid is None) or (not content and schema_requires_fields(schema)):
            raise _refusal("Answer does not match the pending question's schema")
    elif not content or not all(isinstance(value, (str, list)) for value in content.values()):
        raise _refusal("A structured question requires text answers")
    return ElicitationResult(action="accept", content=content or None)


def _target(
    factory: FactoryRuntime,
    project_id: str,
    session_id: str,
) -> tuple[Conversation, dict[str, Conversation | None]]:
    sessions = factory.conversation_store
    if sessions is None:
        raise _refusal("Session storage is unavailable")
    ancestry: dict[str, Conversation | None] = {}
    target = session_in_project(
        sessions,
        session_id,
        project_id,
        target_label_keys=_ANSWER_AUTHORIZATION_LABEL_KEYS,
        lineage_label_keys=_ANSWER_AUTHORIZATION_LABEL_KEYS,
        ancestry=ancestry,
    )
    if target is None or any(
        c and c.project_id not in (None, project_id) for c in ancestry.values()
    ):
        raise _refusal("The target session is outside this Factory project")
    return target, ancestry


def _role_ancestry(
    factory: FactoryRuntime,
    project: Project,
    target: Conversation,
    ancestry: dict[str, Conversation | None],
    identities: dict[str, ProjectIdentity | None],
) -> None:
    current: Conversation | None = target
    while current is not None:
        identity_id = current.labels.get(PROJECT_IDENTITY_LABEL_KEY)
        if identity_id and identity_id not in identities:
            identities[identity_id] = factory.identities.get_identity(project.id, identity_id)
        identity = identities.get(identity_id) if identity_id else None
        if identity is not None and factory.read_live_identity_session(
            project, identity, conversation=current
        ):
            return
        current = ancestry.get(current.parent_conversation_id or "")
    raise _refusal("The target must be a live project role or one of its child workers")


def _answer_target(
    factory: FactoryRuntime, project_id: str, answer: SessionPromptAnswer, source_id: str
):
    event = pending_elicitations.identity_for(answer.session_id, answer.elicitation_id)
    mirrored = (event.get("params") or {}).get("target_session_id") if event else None
    target, ancestry = _target(factory, project_id, mirrored or answer.session_id)
    if target.id == source_id:
        raise _refusal("The router cannot answer its own session prompts")
    if mirrored and answer.session_id not in ancestry:
        raise _refusal("The mirrored prompt must belong to an ancestor of its target")
    return answer.model_copy(update={"session_id": target.id}), target, ancestry


def _require_edit(caller: FactoryCaller) -> None:
    if caller.level < LEVEL_EDIT:
        raise _refusal("Answering a prompt needs edit access to the project")


def log_prompt_answer(project_id: str | None, answer: SessionPromptAnswer, outcome: str) -> None:
    _logger.info(
        "Router prompt answer",
        extra={
            "project_id": project_id,
            "session_id": answer.session_id,
            "elicitation_id": answer.elicitation_id,
            "action": answer.action,
            "outcome": outcome,
        },
    )


def _require_project(factory: FactoryRuntime, project: Project | None) -> Project:
    # The router binding below supplies the Lead witness for Factory membership.
    if (
        project is None
        or not factory.enabled_for(project.user_id)
        or not factory_enabled(project.config)
    ):
        raise _refusal("Factory project is unavailable")
    return project


@dataclass(frozen=True)
class PreparedPromptAnswer:
    original: SessionPromptAnswer
    body: SessionPromptAnswerRequest | None
    target: Conversation
    ancestry: dict[str, Conversation | None]
    project_id: str
    reply: SessionPromptAnswerReply | None = None
    remote_route: WrongReplicaError | None = None


def prepare_prompt_answer(
    request: Request,
    factory: FactoryRuntime,
    source: Conversation,
    project: Project | None,
    user_id: str | None,
    level_cap: int | None,
    credential_owner: str | None,
    answer: SessionPromptAnswer,
) -> PreparedPromptAnswer:
    sessions = factory.conversation_store
    if project is None or sessions is None:
        raise _refusal("The router's source session is unavailable")
    project = _require_project(factory, project)
    project_id = project.id
    identities: dict[str, ProjectIdentity | None] = {}
    if source.project_id != project.id:
        raise _refusal("The router's source session is unavailable")
    # Creator provenance must use the same bounded ownership page as delivery.
    with factory.bounded_session_reads(_ANSWER_AUTHORIZATION_LABEL_KEYS):
        caller = agent_caller(
            factory,
            project,
            source.id,
            user_id,
            level_cap,
            conversation=source,
            credential_owner=credential_owner,
        )
        require_router_source(
            request,
            factory,
            caller,
            action="Answering session prompts",
            refusal=_refusal("Only the project's router can answer its session prompts"),
            project=project,
            conversation=source,
            identities=identities,
        )
    canonical, target, ancestry = _answer_target(factory, project_id, answer, source.id)
    remote_route = None
    try:
        _route(request.app, target, ancestry, canonical)
    except WrongReplicaError as exc:
        if (
            getattr(request.app.state.turn_delivery, "prompt_answers_reach_other_replicas", False)
            is not True
        ):
            return PreparedPromptAnswer(
                answer,
                None,
                target,
                ancestry,
                project.id,
                SessionPromptAnswerReply(outcome="unsupported"),
            )
        remote_route = exc
    except _DeliveryRefusal as exc:
        return PreparedPromptAnswer(answer, None, target, ancestry, project.id, exc.reply)
    _role_ancestry(factory, project, target, ancestry, identities)
    _require_edit(caller)
    found = pending_elicitations.lookup(
        canonical.elicitation_id,
        conversation_id=target.id,
        condition=pending_elicitations.require_bounded_answer_event,
    )
    if found is not None:
        _verdict(canonical, found[1].get("params") or {})
    host = routing_host_session(target, sessions, ancestry=ancestry, label_keys=ROUTING_LABEL_KEYS)
    body = SessionPromptAnswerRequest(
        workspace_id=current_workspace_id(),
        project_id=project.id,
        source_session_id=source.id,
        source_runner_id=source.runner_id or "",
        principal_id=caller.principal_id,
        user_id=caller.user_id,
        level_cap=caller.level_cap,
        host_id=host.host_id if host else None,
        answer=canonical,
    )
    return PreparedPromptAnswer(
        answer, body, target, ancestry, project.id, remote_route=remote_route
    )


async def answer_session_prompt(
    request: Request,
    answer: SessionPromptAnswer,
) -> dict[str, Any]:
    prepared = getattr(request.state, "factory_prompt_answer", None)
    if not isinstance(prepared, PreparedPromptAnswer) or prepared.original != answer:
        raise _refusal("Prompt answers require the gateway's router preflight")
    reply: SessionPromptAnswerReply | None = None
    failure = "delivery_unknown"
    try:
        if prepared.reply is not None:
            reply = prepared.reply
            return reply.model_dump()
        assert prepared.body is not None
        # Peers compare this absolute deadline without skew correction; synchronized clocks
        # must leave room for transit and authorization within the ten-second budget.
        body = prepared.body.model_copy(update={"deadline_epoch": time.time() + 10.0})
        from omnigent.planes.inprocess import InProcessTurnDelivery

        local = InProcessTurnDelivery(request.app, request.app.state.session_inputs)
        try:
            # Reuse preflight's replica choice; the receiver still authorizes delivery live.
            if prepared.remote_route is not None:
                raise prepared.remote_route
            await to_thread_joined(
                _route,
                request.app,
                prepared.target,
                prepared.ancestry,
                body.answer,
            )
            reply = await local.answer_prompt(body)
        except _DeliveryRefusal as exc:
            reply = exc.reply
        except WrongReplicaError:
            delivery = request.app.state.turn_delivery
            if getattr(delivery, "prompt_answers_reach_other_replicas", False) is not True:
                reply = SessionPromptAnswerReply(outcome="unsupported")
            else:
                reply = await delivery.answer_prompt(body)
        return reply.model_dump()
    except OmnigentError:
        failure = "refused"
        raise
    finally:
        log_prompt_answer(
            prepared.project_id,
            prepared.body.answer if prepared.body is not None else answer,
            reply.outcome if reply is not None else failure,
        )


@dataclass
class _DeliveryState:
    started: bool = False
    accepted: bool = False


async def receive_prompt_answer(
    app: Any,
    body: SessionPromptAnswerRequest,
    *,
    resolve: Callable[..., Awaitable[str | None]],
    post_accept: Callable[[Conversation, dict[str, Any]], Awaitable[None]],
) -> SessionPromptAnswerReply:
    limit = time.time() + 10.0
    deadline = min(body.deadline_epoch if body.deadline_epoch is not None else limit, limit)
    state = _DeliveryState()
    try:
        async with asyncio.timeout(max(0, deadline - time.time())):
            return await _receive_prompt_answer(
                app, body, resolve=resolve, post_accept=post_accept, deadline=deadline, state=state
            )
    except _DeliveryRefusal as exc:
        return SessionPromptAnswerReply(outcome="delivery_unknown") if state.started else exc.reply
    except TimeoutError:
        return SessionPromptAnswerReply(
            outcome="accepted"
            if state.accepted
            else "delivery_unknown"
            if state.started
            else "not_delivered"
        )
    except Exception:
        if state.accepted:
            return SessionPromptAnswerReply(outcome="accepted")
        if state.started:
            return SessionPromptAnswerReply(outcome="delivery_unknown")
        raise


async def _receive_prompt_answer(
    app: Any,
    body: SessionPromptAnswerRequest,
    *,
    resolve: Callable[..., Awaitable[str | None]],
    post_accept: Callable[[Conversation, dict[str, Any]], Awaitable[None]],
    deadline: float,
    state: _DeliveryState,
) -> SessionPromptAnswerReply:
    """Reauthorize trusted plane claims without manufacturing an owner HTTP request."""
    if body.workspace_id != current_workspace_id():
        raise _refusal("The target is outside this workspace")
    factory: FactoryRuntime = app.state.factory
    sessions = factory.conversation_store
    if sessions is None:
        return SessionPromptAnswerReply(outcome="unsupported")
    append_items = sessions.append
    answer = body.answer

    def authorize():
        _check_deadline(deadline)
        project = _require_project(factory, factory.project(body.project_id, refresh_gate=False))
        canonical, target, ancestry = _answer_target(
            factory, body.project_id, answer, body.source_session_id
        )
        client = _route(
            app,
            target,
            ancestry,
            canonical,
            runtime_check=canonical.action == "accept",
        )
        identities: dict[str, ProjectIdentity | None] = {}
        _role_ancestry(factory, project, target, ancestry, identities)
        sessions = factory.conversation_store
        source = ancestry.get(body.source_session_id) or (
            sessions.get_conversation(
                body.source_session_id, label_keys=_ANSWER_AUTHORIZATION_LABEL_KEYS
            )
            if sessions
            else None
        )
        if (
            source is None
            or source.id == target.id
            or source.project_id != project.id
            or source.runner_id != body.source_runner_id
            or factory.owner_of_session(source) != body.principal_id
        ):
            raise _refusal("The router's source authority changed")
        caps = [
            value
            for value in (body.level_cap, effective_level_cap(source.labels, forwarded=True))
            if value is not None
        ]
        caller = agent_caller(
            factory,
            project,
            source.id,
            body.user_id,
            min(caps) if caps else None,
            conversation=source,
            credential_owner=body.principal_id,
        )
        require_router_binding(
            factory,
            source,
            project,
            action="Answering session prompts",
            refusal=_refusal("The project's router binding changed"),
            identities=identities,
        )
        _require_edit(caller)
        parents: list[str] = []
        current = target
        while current.parent_conversation_id is not None:
            parent = ancestry.get(current.parent_conversation_id)
            if parent is None:
                break
            parents.append(parent.id)
            current = parent
        return caller, canonical, target, client, tuple(parents), ancestry

    # Timeout may abandon this read-only pass; only its awaited continuation can send.
    with factory.bounded_session_reads(_ANSWER_AUTHORIZATION_LABEL_KEYS):
        caller, answer, target, client, parents, ancestry = await asyncio.to_thread(authorize)

    identity = pending_elicitations.AnswerEventIdentity()
    found = await to_thread_joined(
        pending_elicitations.lookup,
        answer.elicitation_id,
        conversation_id=target.id,
        condition=identity.capture,
    )
    router = app.state.runner_router
    if found is None:
        resolution = await to_thread_joined(
            pending_elicitations.native_resolution_for, target.id, answer.elicitation_id
        )
        return SessionPromptAnswerReply(
            outcome="expired" if resolution == "unanswered" else "stale"
        )
    params = found[1].get("params") or {}
    mirrored = params.get("target_session_id")
    if mirrored and mirrored != target.id:
        return SessionPromptAnswerReply(outcome="unsupported")
    verdict = _verdict(answer, params)
    answer_id = uuid.uuid4().hex

    async def before_send() -> str | None:
        if time.time() >= deadline:
            return "not_delivered"
        if not await to_thread_joined(
            pending_elicitations.generation_is_current,
            target.id,
            answer.elicitation_id,
            answer.generation,
        ):
            return "stale"
        # Lock contention cannot extend the last admission point past the deadline.
        if time.time() >= deadline:
            return "not_delivered"
        state.started = True
        return None

    resolve_data = {
        "elicitation_id": answer.elicitation_id,
        **verdict.model_dump(exclude_none=True),
    }
    outcome = "delivery_unknown"

    def accepted() -> None:
        state.accepted = True

    try:
        outcome = await resolve(
            target.id,
            resolve_data,
            router,
            factory.conversation_store,
            generation=answer.generation,
            pending_event=found[1],
            pending_condition=identity.matches,
            before_send=before_send,
            deadline_epoch=deadline,
            runner_client=client,
            conversation=target,
            question_ancestor_ids=parents,
            question_conversations={
                key: conv for key, conv in ancestry.items() if conv is not None
            },
            resolved_by=caller.user_id,
            on_accepted=accepted,
        )
        outcome = (
            "accepted"
            if state.accepted
            else "delivery_unknown"
            if outcome in (None, "accepted")
            else outcome
        )
    except BaseException:
        outcome = (
            "accepted"
            if state.accepted
            else "delivery_unknown"
            if state.started
            else "not_delivered"
        )
        raise
    finally:
        if outcome not in ("accepted", "delivery_unknown"):
            state.started = False
        if state.accepted:

            async def complete() -> None:
                work: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
                    ("policy writes", lambda: post_accept(target, resolve_data)),
                    (
                        "session attribution",
                        lambda: to_thread_joined(
                            append_items,
                            target.id,
                            [
                                NewConversationItem(
                                    type="resource_event",
                                    response_id=answer_id,
                                    data=ResourceEventData(
                                        event_type="response.elicitation_resolved",
                                        resource_type="elicitation",
                                        resource_id=answer.elicitation_id,
                                        resource={
                                            "action": answer.action,
                                            "actor": {
                                                "user_id": caller.user_id,
                                                "session_id": caller.source_session_id,
                                            },
                                        },
                                    ),
                                )
                            ],
                        ),
                    ),
                ]
                for step, operation in work:
                    try:
                        await operation()
                    except Exception as exc:  # noqa: BLE001 - bookkeeping cannot revoke a verdict
                        # Policy values and SQL parameters must not enter this warning.
                        _logger.warning(
                            "Prompt answer bookkeeping failed: %s "
                            "(session_id=%s elicitation_id=%s exception_type=%s)",
                            step,
                            target.id,
                            answer.elicitation_id,
                            type(exc).__name__,
                            extra={"exception_type": type(exc).__name__},
                        )

            # A confirmed verdict survives cancellation of its request or deadline.
            await await_joined(complete())
    return SessionPromptAnswerReply.model_validate({"outcome": outcome})
