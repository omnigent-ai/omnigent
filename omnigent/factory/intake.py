"""File an attributed request on another Factory board without opening that board."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import board_reads, redaction, tickets
from omnigent.factory.access import not_found, project_access
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, ProjectIdentity
from omnigent.factory.instructions import WRAPPER_TAGS, defuse_tags, fenced_data
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import (
    COORDINATION_LABEL_KEYS,
    LIVE_IDENTITY_LABEL_KEYS,
    FactoryRuntime,
)
from omnigent.factory.stages import project_stages
from omnigent.factory.ticket_store import EventActor, parse_id
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server import factory_turn_cap
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS

AUDIT_STREAM = "ticket_intakes"


class IntakeTicket(BaseModel):
    """Only the text the target project's Lead will triage."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=tickets.TITLE_MAX_CHARS)
    description: str = Field(default="", max_length=tickets.DESCRIPTION_MAX_CHARS)


class FileTicket(IntakeTicket):
    """The explicit destination of a ticket-file tool call."""

    project_id: str = Field(min_length=1, max_length=64)


class LeadMessage(BaseModel):
    """Only the destination and untrusted message come from the tool caller."""

    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=SESSION_MESSAGE_MAX_CHARS)


def filed_for_person(
    factory: FactoryRuntime,
    source: Conversation,
    actor: dict[str, str] | None,
) -> str | None:
    """Use the verified turn's person, falling back only to the session's owner."""
    if (actor or {}).get("level_cap") is not None:
        raise OmnigentError(
            "Capped turns cannot file cross-project requests", code=ErrorCode.FORBIDDEN
        )
    user_id = (actor or {}).get("run_as") or factory.owner_of_session(source)
    if user_id is None and factory.authenticated:
        raise OmnigentError(
            "The person this intake request acts for cannot be resolved",
            code=ErrorCode.FORBIDDEN,
        )
    return user_id


def authorize_person(
    factory: FactoryRuntime,
    source: Conversation,
    own: Project,
    target: Project,
    actor: dict[str, str] | None,
) -> str | None:
    """Use the source project's owner-scoped Editor grants, keeping requester attribution."""
    filed_for = filed_for_person(factory, source, actor)
    for project in (own, target):
        project_access(factory, project.id, own.user_id, min_level=LEVEL_EDIT)
    return filed_for


def intake_requester(filed_for: str | None) -> str | None:
    """Keep the same requester and approval rules as a ticket filed by this person."""
    return filed_for


def reserve_admission(
    factory: FactoryRuntime,
    own: Project,
    target: Project,
    source: Conversation,
    filed_for: str | None,
    *,
    kind: str | None = None,
) -> str:
    """Reserve before filing or enqueueing. A later failure may consume a slot."""
    from omnigent.factory.beta.store import BetaCapError, BetaRateLimitError

    request_id = uuid.uuid4().hex
    try:
        recorded = factory.beta.record_ticket_intake(
            target.id,
            own.id,
            {
                "v": 1,
                "source_project_id": own.id,
                "source_session_id": source.id,
                "filed_for": filed_for,
                "request_id": request_id,
                **({"kind": kind} if kind else {}),
            },
        )
    except (BetaRateLimitError, BetaCapError):
        raise
    except Exception as exc:
        raise OmnigentError(
            "Ticket intake requires a working quota and audit store",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    if not recorded:
        raise not_found()
    return request_id


def queued_lead_source(
    factory: FactoryRuntime,
    source: Conversation,
    target: Project,
    session_id: str,
    person: str | None,
) -> Project:
    """Only a linked Lead pair may replay a saved input across projects."""
    own = board_reads.core_project(factory, source.project_id)
    board_reads.require_reader(own, target)
    factory.require_coordination(
        source.id,
        "Messaging another project's Lead",
        conversation=source,
        label_keys=COORDINATION_LABEL_KEYS,
    )
    # agent_caller verifies that the source still holds this role.
    if source.labels.get(PROJECT_IDENTITY_LABEL_KEY) != LEAD_IDENTITY_UUID:
        raise not_found()
    lead = factory.identities.get_identity(target.id, LEAD_IDENTITY_UUID)
    if lead is None or lead.active_session_id != session_id:
        raise not_found()
    for project in (own, target):
        if (factory.project_level(project, person) or 0) < LEVEL_EDIT:
            raise not_found()
    return own


@dataclass(frozen=True)
class LeadMessageAccess:
    """Project and role checks shared by preflight and execution of one message."""

    own: Project
    target: Project
    source_lead: ProjectIdentity
    target_lead: ProjectIdentity


def preflight_message(
    factory: FactoryRuntime,
    source: Conversation,
    actor: dict[str, str] | None,
    target_id: str,
) -> LeadMessageAccess:
    """Require the link and the source owner's Editor grants before tool policies run."""
    own, target = board_reads.preflight(factory, source, target_id)
    board_reads.require_reader(own, target)
    filed_for_person(factory, source, actor)
    source_lead = factory.active_lead(own)
    target_lead = factory.active_lead(target)
    # The source owner manages the source project by definition.
    level = factory.project_level(target, own.user_id, lead=target_lead)
    if level is None:
        raise not_found()
    if level < LEVEL_EDIT:
        raise OmnigentError("This needs Editor access to the project", code=ErrorCode.FORBIDDEN)
    return LeadMessageAccess(own, target, source_lead, target_lead)


async def message_lead(
    factory: FactoryRuntime,
    source: Conversation,
    actor: dict[str, str] | None,
    arguments: LeadMessage,
    request: Request | None,
) -> dict[str, Any]:
    """Admit a message only while the linked project's Lead can receive it."""
    from omnigent.planes.inprocess import enqueue_lead_message

    board_reads.require_open(factory)
    if request is None:
        raise OmnigentError("Session delivery is unavailable", code=ErrorCode.STORAGE_UNAVAILABLE)

    def admit() -> tuple[Conversation, str | None, int | None, SessionEventInput]:
        access: LeadMessageAccess | None = getattr(request.state, "lead_message_access", None)
        # A policy can transform the destination, and direct calls have no preflight.
        if (
            access is None
            or access.own.id != source.project_id
            or access.target.id != parse_id(arguments.project_id)
        ):
            access = preflight_message(factory, source, actor, arguments.project_id)
        own, target = access.own, access.target
        if not factory.enabled_for(own.user_id) or not factory.enabled_for(target.user_id):
            raise not_found()
        board_reads.require_source_role(
            factory, own, source, actor, access.source_lead, reading=False
        )
        # The verified turn opener can change the acting person after preflight.
        person = filed_for_person(factory, source, actor)
        if person != own.user_id and any(
            (factory.project_level(project, person, lead=lead) or 0) < LEVEL_EDIT
            for project, lead in ((own, access.source_lead), (target, access.target_lead))
        ):
            raise OmnigentError(
                "Messaging needs Editor on both projects", code=ErrorCode.FORBIDDEN
            )

        lead = access.target_lead
        session = factory.project_session(
            target, lead.active_session_id, label_keys=LIVE_IDENTITY_LABEL_KEYS
        )
        if (
            session is None
            or factory.live_identity_session(target, lead, read_only=True, conversation=session)
            is None
        ):
            raise OmnigentError(
                "The target project has no live Lead. File a ticket instead.",
                code=ErrorCode.FACTORY_ROUTER_UNAVAILABLE,
            )
        cap = None
        if own.user_id != target.user_id or person != target.user_id:
            if not factory_turn_cap.enabled(request.app, target.user_id):
                raise OmnigentError(
                    "These messages require forwarded turn caps. File a ticket instead.",
                    code=ErrorCode.FORBIDDEN,
                )
            cap = LEVEL_EDIT

        sender = board_reads.encoded_data(
            {
                "project_name": own.name,
                "project_id": own.id,
                "lead_session_id": source.id,
                "acting_for": person,
            }
        )
        message = tickets._text(arguments.message, "message", SESSION_MESSAGE_MAX_CHARS)
        body = board_reads._framed({"message": message})
        request_id = reserve_admission(factory, own, target, source, person, kind="lead_message")
        event = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "stable_id": request_id,
                "content": [{"type": "input_text", "text": f"Sender: {sender}\n{body}"}],
            },
        )
        return session, person, cap, event

    session, person, cap, event = await to_thread_joined(admit)
    await enqueue_lead_message(
        request, session, event, source_session_id=source.id, person=person, cap=cap
    )
    return {"object": "project.lead_message", "project_id": session.project_id, "queued": True}


def file_ticket(
    factory: FactoryRuntime,
    source: Conversation,
    actor: dict[str, str] | None,
    arguments: FileTicket,
) -> dict[str, Any]:
    """Authorize the turn's person, reserve admission and create the ticket once."""
    board_reads.core_project(factory, arguments.project_id)
    own = board_reads.core_project(factory, source.project_id)
    filed_for = filed_for_person(factory, source, actor)
    effective_actor = {"run_as": filed_for} if filed_for is not None else None
    own, target, _ = board_reads.authorize_lead(
        factory,
        source,
        effective_actor,
        arguments.project_id,
        reading=False,
    )
    filed_for = authorize_person(factory, source, own, target, effective_actor)
    found: list[dict[str, Any]] = []
    title = redaction.scan_text(
        tickets._text(arguments.title, "title", tickets.TITLE_MAX_CHARS),
        "title",
        found,
    )[: tickets.TITLE_MAX_CHARS]
    description = redaction.scan_text(arguments.description, "description", found)
    title = defuse_tags(title, WRAPPER_TAGS)
    description = fenced_data(
        "FOREIGN_TICKET",
        f"Request from project {own.id}",
        description,
    )
    if len(description) > tickets.DESCRIPTION_MAX_CHARS:
        raise OmnigentError(
            "The description, including its safety wrapper and escaped text, "
            f"can be at most {tickets.DESCRIPTION_MAX_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    payload: dict[str, Any] = {
        "title": title,
        "description": description,
        "labels": [],
        "source": {"project_id": own.id},
    }
    if found:
        payload["redacted"] = found

    def choose(project: Project | None) -> tuple[str, dict[str, Any]]:
        if project is None:
            raise not_found()
        stage = project_stages(factory_settings(project.config)).initial
        return stage.id, {"stage": stage.snapshot()}

    payload["source"]["request_id"] = reserve_admission(factory, own, target, source, filed_for)
    with tickets._store_errors():
        # Keep the created event, so the intake route can push it.
        ticket, recorded = factory.tickets.create_ticket_recording(
            target.id,
            title=title,
            description=description,
            choose_stage=choose,
            actor=EventActor(user_id=filed_for),
            requested_by=intake_requester(filed_for),
            payload=payload,
        )
    # Use the normal created-event path, with its saved author and delivery rules.
    factory.ticket_events_written(ticket, recorded)
    redaction.log_stored_redactions(target.id, found)
    return {"object": "project.intake_ticket", "project_id": target.id, "id": ticket.id}


def read_audit(
    factory: FactoryRuntime,
    target: Project,
    *,
    after: str | None,
    limit: int,
) -> dict[str, Any]:
    """Return a bounded admission page, without exposing foreign project names or text."""
    from omnigent.factory.beta.store import BetaStoreError, day_of

    now = int(time.time())
    try:
        page = factory.beta.read_events(
            target.id,
            AUDIT_STREAM,
            first_day=day_of(now - 86400),
            last_day=day_of(now),
            after=after,
            limit=limit,
        )
    except BetaStoreError as exc:
        raise OmnigentError("Invalid audit cursor", code=ErrorCode.INVALID_INPUT) from exc
    data = []
    for event in page.items:
        payload = event.payload
        if (
            event.created_at < now - 86400
            or type(payload.get("v")) is not int
            or payload["v"] != 1
            or not isinstance(payload.get("source_project_id"), str)
            or parse_id(payload["source_project_id"]) is None
            or not isinstance(payload.get("source_session_id"), str)
            or not payload["source_session_id"].strip()
            or "filed_for" not in payload
            or (payload["filed_for"] is not None and not isinstance(payload["filed_for"], str))
            or not isinstance(payload.get("request_id"), str)
            or parse_id(payload["request_id"]) is None
        ):
            continue
        data.append(
            {
                "source_project_id": payload["source_project_id"],
                "source_session_id": payload["source_session_id"],
                "filed_for": payload["filed_for"],
                "request_id": payload["request_id"],
                "created_at": event.created_at,
                **({"kind": "lead_message"} if payload.get("kind") == "lead_message" else {}),
            }
        )
    return {"object": "project.intake_audit", "data": data, "next_cursor": page.next_cursor}
