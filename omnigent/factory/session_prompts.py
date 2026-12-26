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
from sqlalchemy.orm import Session

from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import now_epoch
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
from omnigent.factory.ticket_store import (
    PromptCitationUsedError,
    Ticket,
    TicketEvent,
    TicketStoreError,
)
from omnigent.inner._subprocess_lifecycle import await_joined, to_thread_joined
from omnigent.planes.api import (
    PromptAnswerCitation,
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
_logger = logging.getLogger(__name__)


def _refusal(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


class CitationRefusal(OmnigentError):
    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message, code=ErrorCode.FORBIDDEN)
        self.reply = SessionPromptAnswerReply(outcome="refused", reason_code=reason_code)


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
    allow_remote: bool,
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
    except WrongReplicaError:
        if not allow_remote:
            raise
        if (
            getattr(app.state.turn_delivery, "prompt_answers_reach_other_replicas", False)
            is not True
        ):
            raise _DeliveryRefusal("unsupported") from None
    except OmnigentError as exc:
        if exc.code != ErrorCode.RUNNER_UNAVAILABLE:
            raise
        raise _DeliveryRefusal("not_delivered") from exc
    return None


def prompt_answer_kind(params: dict[str, Any]) -> Literal["question", "permission", "unsupported"]:
    """Keep the affirmative-form policy in one place; denials do not depend on this kind."""
    pi = params.get("pi_extension_ui")
    if (
        (isinstance(pi, dict) and pi.get("method") == "confirm")
        or params.get("tool_name") == "ExitPlanMode"
        or params.get("phase") == "codex_permissions_approval"
        or params.get("exit_plan_mode") is not None
    ):
        return "unsupported"
    if isinstance(params.get("ask_user_question"), dict):
        return "question"
    if params.get("phase") in {
        "pre_tool_use",
        "tool_call",
        "tool_result",
        "request",
        "llm_request",
        "llm_response",
        "codex_command_approval",
        "codex_file_change_approval",
        "codex_apply_patch_approval",
    }:
        return "permission"
    if (
        params.get("mode") == "form"
        and params.get("phase") in (None, "mcp_elicitation", "codex_mcp_elicitation")
        and isinstance(params.get("requestedSchema"), dict)
    ):
        return "question"
    return "unsupported"


def _verdict(answer: SessionPromptAnswer, params: dict[str, Any]) -> ElicitationResult:
    if answer.action != "accept":
        return ElicitationResult(action=answer.action)
    kind = prompt_answer_kind(params)
    if kind == "unsupported":
        raise _refusal("This prompt cannot be accepted by the router; answer it in person")
    if kind == "permission":
        if answer.citation is None:
            raise _refusal("Permission approval requires a verified owner ticket-comment citation")
        return ElicitationResult(action="accept")
    content = {k: v for k, v in (answer.content or {}).items() if k not in _PERSISTENCE_FIELDS}
    schema = params.get("requestedSchema")
    if isinstance(schema, dict):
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
    labels = tuple(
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
    target = session_in_project(
        sessions,
        session_id,
        project_id,
        target_label_keys=labels,
        lineage_label_keys=labels,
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
) -> dict[str, Conversation | None]:
    current: Conversation | None = target
    eligible: dict[str, Conversation | None] = {}
    while current is not None:
        eligible[current.id] = current
        identity_id = current.labels.get(PROJECT_IDENTITY_LABEL_KEY)
        if identity_id and identity_id not in identities:
            identities[identity_id] = factory.identities.get_identity(project.id, identity_id)
        identity = identities.get(identity_id) if identity_id else None
        if identity is not None and factory.read_live_identity_session(
            project, identity, conversation=current
        ):
            return eligible
        current = ancestry.get(current.parent_conversation_id or "")
    raise _refusal("The target must be a live project role or one of its child workers")


def _answer_target(factory: FactoryRuntime, project_id: str, answer: SessionPromptAnswer):
    found = pending_elicitations.lookup(answer.elicitation_id, conversation_id=answer.session_id)
    mirrored = (found[1].get("params") or {}).get("target_session_id") if found else None
    target, ancestry = _target(factory, project_id, mirrored or answer.session_id)
    if mirrored and answer.session_id not in ancestry:
        raise _refusal("The mirrored prompt must belong to an ancestor of its target")
    return answer.model_copy(update={"session_id": target.id}), target, ancestry


def _citation(
    factory: FactoryRuntime,
    project: Project,
    answer: SessionPromptAnswer,
    *,
    session: Session | None = None,
    require_published: bool = True,
) -> PromptAnswerCitation | None:
    citation = answer.citation
    if citation is None or answer.action != "accept":
        return None
    published = pending_elicitations.published_at_for(answer.session_id, answer.elicitation_id)
    if published is None and require_published:
        raise CitationRefusal(
            "citation_publish_time_missing", "The prompt has no trusted publish time"
        )
    event = factory.tickets.get_event(
        project.id, citation.ticket_id, citation.event_id, session=session
    )
    if (
        event is None
        or event.workspace_id != current_workspace_id()
        or event.project_id != project.id
        or event.kind != "comment"
        or event.actor.user_id != project.user_id
        or project.user_id is None
        or event.actor.session_id is not None
        or event.actor.agent_id is not None
        or event.actor.level_cap is not None
        or not 0 <= now_epoch() - event.created_at <= 24 * 60 * 60
    ):
        raise _refusal(
            "Citation must be an in-person comment from the current project owner, "
            "at most 24 hours old"
        )
    # Both timestamps truncate to seconds; equality cannot establish consent after publication.
    if published is not None and event.created_at <= published:
        raise CitationRefusal("citation_before_prompt", "The owner comment predates this prompt")
    return PromptAnswerCitation(
        kind="ticket_comment", ticket_id=event.ticket_id, event_id=event.id
    )


def _evidence(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    answer: SessionPromptAnswer,
    ancestry: dict[str, Conversation | None],
    *,
    session: Session | None = None,
) -> PromptAnswerCitation | None:
    if caller.level < LEVEL_EDIT:
        raise _refusal("Answering a prompt needs edit access to the project")
    ticket_ids = set(answer.ticket_ids) | (
        {answer.citation.ticket_id} if answer.citation and answer.action == "accept" else set()
    )
    try:
        linked = factory.tickets.linked_prompt_tickets(
            caller.project.id, list(ticket_ids), list(ancestry), session=session
        )
    except TicketStoreError as exc:
        raise _refusal(str(exc)) from exc
    if not ticket_ids.issubset(linked):
        raise _refusal("Ticket is not linked to the target session or its role ancestor")
    # A source replica can verify comment provenance even when only the target
    # replica knows the opening time. The receiver and commit require that time.
    return _citation(
        factory,
        caller.project,
        answer,
        session=session,
        require_published=pending_elicitations.lookup(
            answer.elicitation_id, conversation_id=answer.session_id
        )
        is not None,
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
    reply: SessionPromptAnswerReply | None = None


def prepare_prompt_answer(
    request: Request,
    factory: FactoryRuntime,
    source_id: str,
    project_id: str | None,
    user_id: str | None,
    level_cap: int | None,
    credential_owner: str | None,
    answer: SessionPromptAnswer,
) -> PreparedPromptAnswer:
    sessions = factory.conversation_store
    if project_id is None or sessions is None:
        raise _refusal("The router's source session is unavailable")
    project = _require_project(factory, factory.project(project_id, refresh_gate=False))
    identities: dict[str, ProjectIdentity | None] = {}
    source = sessions.get_conversation(source_id)
    if source is None or source.project_id != project.id:
        raise _refusal("The router's source session is unavailable")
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
    canonical, target, ancestry = _answer_target(factory, project_id, answer)
    try:
        _route(request.app, target, ancestry, canonical, allow_remote=True)
    except _DeliveryRefusal as exc:
        return PreparedPromptAnswer(answer, None, target, ancestry, exc.reply)
    eligible = _role_ancestry(factory, project, target, ancestry, identities)
    citation = _evidence(factory, caller, canonical, eligible)
    if citation is not None:
        canonical = canonical.model_copy(update={"citation": citation})
    found = pending_elicitations.lookup(canonical.elicitation_id, conversation_id=target.id)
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
    return PreparedPromptAnswer(answer, body, target, ancestry)


async def answer_session_prompt(
    request: Request,
    answer: SessionPromptAnswer,
) -> dict[str, Any]:
    refusal = getattr(request.state, "factory_prompt_answer_refusal", None)
    if refusal is not None and refusal[0] == answer:
        return refusal[1].model_dump()
    prepared = getattr(request.state, "factory_prompt_answer", None)
    if not isinstance(prepared, PreparedPromptAnswer) or prepared.original != answer:
        raise _refusal("Prompt answers require the gateway's router preflight")
    if prepared.reply is not None:
        return prepared.reply.model_dump()
    assert prepared.body is not None
    body = prepared.body.model_copy(update={"deadline_epoch": time.time() + 10.0})
    from omnigent.planes.inprocess import InProcessTurnDelivery

    local = InProcessTurnDelivery(request.app, request.app.state.session_inputs)
    try:
        await to_thread_joined(
            _route,
            request.app,
            prepared.target,
            prepared.ancestry,
            body.answer,
            allow_remote=False,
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
    except CitationRefusal as exc:
        if state.started:
            return SessionPromptAnswerReply(outcome="delivery_unknown")
        return exc.reply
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
        canonical, target, ancestry = _answer_target(factory, body.project_id, answer)
        client = _route(
            app,
            target,
            ancestry,
            canonical,
            allow_remote=False,
            runtime_check=canonical.action == "accept",
        )
        identities: dict[str, ProjectIdentity | None] = {}
        eligible = _role_ancestry(factory, project, target, ancestry, identities)
        sessions = factory.conversation_store
        source = ancestry.get(body.source_session_id) or (
            sessions.get_conversation(body.source_session_id) if sessions else None
        )
        if (
            source is None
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
        citation = _evidence(factory, caller, canonical, eligible)
        if citation is not None:
            canonical = canonical.model_copy(update={"citation": citation})
        parents: list[str] = []
        current = target
        while current.parent_conversation_id is not None:
            parent = ancestry.get(current.parent_conversation_id)
            if parent is None:
                break
            parents.append(parent.id)
            current = parent
        return caller, canonical, target, eligible, client, tuple(parents), ancestry

    # Timeout may abandon this read-only pass; only its awaited continuation can send.
    caller, answer, target, eligible, client, parents, ancestry = await asyncio.to_thread(
        authorize
    )

    found = await to_thread_joined(
        pending_elicitations.lookup, answer.elicitation_id, conversation_id=target.id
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
    written: list[tuple[Ticket, TicketEvent]] = []
    approval_citation = answer.citation if answer.action == "accept" else None
    destinations = list(
        dict.fromkeys(
            [*answer.ticket_ids, *([approval_citation.ticket_id] if approval_citation else [])]
        )
    )
    # Generations and audit IDs correlate records; they confer no router authority.
    # Reserve the cited comment on its own ticket using the existing event primary key.
    # Unknown or accepted delivery keeps the reservation; definite failures release it.
    answer_id = (
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"omnigent:prompt-citation:{caller.project.id}:{approval_citation.event_id}",
        ).hex
        if approval_citation
        else uuid.uuid4().hex
    )

    async def audit() -> None:
        nonlocal written
        if not await asyncio.to_thread(factory.enabled_for, caller.project.user_id):
            raise _refusal("Factory project is unavailable")

        def commit(project: Project, session: Session) -> set[str]:
            _check_deadline(deadline)
            if not factory_enabled(project.config):
                raise _refusal("Factory project is unavailable")
            if project.user_id != caller.project.user_id:
                raise _refusal("The project owner changed before audit commit")
            if not pending_elicitations.generation_is_current(
                target.id, answer.elicitation_id, answer.generation
            ):
                raise _refusal("The prompt generation changed before audit commit")
            # Only keyed reads on the transaction's own connection run under the lock.
            _citation(factory, project, answer, session=session)
            linked = factory.tickets.linked_prompt_tickets(
                project.id, destinations, list(eligible), session=session
            )
            _check_deadline(deadline)
            return linked

        payload: dict[str, Any] = {
            "type": "prompt_answer",
            "version": 1,
            "target_session_id": target.id,
            "elicitation_id": answer.elicitation_id,
            "generation": answer.generation,
            "action": answer.action,
            "content_recorded": False,
            "outcome": "delivery_unknown",
        }
        if approval_citation is not None:
            payload["citation"] = approval_citation.model_dump()

        def record() -> None:
            nonlocal written
            try:
                written = factory.tickets.record_prompt_answer(
                    caller.project.id,
                    destinations,
                    answer_id=answer_id,
                    payload=payload,
                    actor=caller.actor,
                    authorize=commit,
                    citation_ticket_id=approval_citation.ticket_id if approval_citation else None,
                )
            except PromptCitationUsedError as exc:
                raise CitationRefusal("citation_reused", str(exc)) from exc
            finally:
                for ticket, event in written:
                    factory.ticket_events_written(ticket, [event])

        await to_thread_joined(record)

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
            before_resolve=audit,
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
    except BaseException as exc:
        outcome = (
            "accepted"
            if state.accepted
            else "delivery_unknown"
            if state.started
            else "not_delivered"
        )
        if not state.accepted and isinstance(exc, TicketStoreError):
            raise _refusal(str(exc)) from exc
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
                if written:
                    work.append(
                        (
                            "audit receipt",
                            lambda: to_thread_joined(
                                factory.tickets.finish_prompt_answer,
                                caller.project.id,
                                destinations,
                                written[0][1].id,
                                "accepted",
                            ),
                        )
                    )
                for step, operation in work:
                    for _ in range(2 if step == "audit receipt" else 1):
                        try:
                            await operation()
                            break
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
        elif written:
            await to_thread_joined(
                factory.tickets.finish_prompt_answer,
                caller.project.id,
                destinations,
                written[0][1].id,
                outcome,
            )
    return SessionPromptAnswerReply.model_validate({"outcome": outcome})
