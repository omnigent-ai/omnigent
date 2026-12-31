"""File an attributed request on another Factory board without opening that board."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import board_reads, redaction, tickets
from omnigent.factory.access import author_kind, not_found, project_access
from omnigent.factory.instructions import WRAPPER_TAGS, defuse_tags, fenced_data
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.stages import project_stages
from omnigent.factory.ticket_store import EventActor, parse_id
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

AUDIT_STREAM = "ticket_intakes"


class IntakeTicket(BaseModel):
    """Only the text the target project's Lead will triage."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=tickets.TITLE_MAX_CHARS)
    description: str = Field(default="", max_length=tickets.DESCRIPTION_MAX_CHARS)


class FileTicket(IntakeTicket):
    """The explicit destination of a ticket-file tool call."""

    project_id: str = Field(min_length=1, max_length=64)


@dataclass(frozen=True)
class PreparedIntake:
    """Verified source, actor and core project rows for one filing attempt."""

    source: Conversation
    actor: dict[str, str] | None
    projects: tuple[Project, Project]


def prepare_intake(
    factory: FactoryRuntime,
    source: Conversation,
    actor: dict[str, str] | None,
    target_id: str,
    *,
    projects: tuple[Project, Project] | None = None,
) -> PreparedIntake:
    """Keep verified filing inputs for a local continuation after a remote refusal."""
    if projects is None:
        target = board_reads.core_project(factory, target_id)
        own = board_reads.core_project(factory, source.project_id)
        projects = (own, target)
    user_id = filed_for_person(factory, source, actor)
    effective_actor = {"run_as": user_id} if user_id is not None else None
    return PreparedIntake(source, effective_actor, projects)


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
    *,
    reuse_projects: bool = False,
) -> str | None:
    """Use the source project's owner-scoped Editor grants, keeping requester attribution."""
    filed_for = filed_for_person(factory, source, actor)
    for project in (own, target):
        project_access(
            factory,
            project.id,
            own.user_id,
            min_level=LEVEL_EDIT,
            project=project if reuse_projects else None,
        )
    return filed_for


def intake_requester(filed_for: str | None) -> str | None:
    """Keep the same requester and approval rules as a ticket filed by this person."""
    return filed_for


def ticket_write_limit_error(
    error: Exception,
) -> tuple[Literal["rate_limited", "conflict"], str, int | None] | None:
    """Describe write limits without exposing storage-specific exception types."""
    from omnigent.factory.beta.store import BetaCapError, BetaRateLimitError

    if isinstance(error, BetaRateLimitError):
        return "rate_limited", str(error), error.retry_after_seconds
    if isinstance(error, BetaCapError):
        return "conflict", str(error), None
    return None


def ticket_write_rate_limit_error(message: str, retry_after: int | None) -> Exception:
    """Restore an intake limit's HTTP handling without exposing its storage type."""
    from omnigent.factory.beta.store import BetaRateLimitError

    return BetaRateLimitError(message, retry_after_seconds=retry_after or 1)


def reserve_admission(
    factory: FactoryRuntime,
    own: Project,
    target: Project,
    source: Conversation,
    filed_for: str | None,
) -> str:
    """Commit admission before creating the ticket; a failed create may consume a slot."""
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


def resolve_intake_person(
    factory: FactoryRuntime,
    source: Conversation,
    actor: dict[str, str] | None,
    target_project_id: str,
) -> str | None:
    """Check core gates before resolving the person an intake acts for."""
    board_reads.core_project(factory, target_project_id)
    board_reads.core_project(factory, source.project_id)
    return filed_for_person(factory, source, actor)


def file_ticket(
    factory: FactoryRuntime,
    source: Conversation,
    actor: dict[str, str] | None,
    arguments: FileTicket,
    *,
    projects: tuple[Project, Project] | None = None,
) -> dict[str, Any]:
    """Authorize the turn's person, reserve admission and create the ticket once."""
    filed_for = (
        resolve_intake_person(factory, source, actor, arguments.project_id)
        if projects is None
        else filed_for_person(factory, source, actor)
    )
    effective_actor = {"run_as": filed_for} if filed_for is not None else None
    own, target, _ = board_reads.authorize_lead(
        factory,
        source,
        effective_actor,
        arguments.project_id,
        reading=False,
        projects=projects,
    )
    filed_for = authorize_person(
        factory, source, own, target, effective_actor, reuse_projects=projects is not None
    )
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
    factory.queue_usage(
        "ticket.filed",
        project_id=target.id,
        session_id=source.id,
        author=author_kind(source.id, source.labels.get(PROJECT_IDENTITY_LABEL_KEY)),
        subject_id=ticket.id,
    )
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
            }
        )
    return {"object": "project.intake_audit", "data": data, "next_cursor": page.next_cursor}
