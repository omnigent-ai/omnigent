"""Check that a Factory tool call comes from its project's own router session."""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.errors import OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    ROUTER_SETTING,
    ProjectIdentity,
    effective_router,
    retired_identities,
)
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import (
    COORDINATION_LABEL_KEYS,
    LIVE_IDENTITY_LABEL_KEYS,
    FactoryRuntime,
)
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.util.uuid import normalize_uuid

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.entities import Conversation, Project


def require_router_source(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    action: str,
    refusal: OmnigentError,
    lead_only: bool = False,
    project: Project | None = None,
    conversation: Conversation | None = None,
    identities: dict[str, ProjectIdentity | None] | None = None,
) -> tuple[Conversation, Project]:
    """The session *request* verifiably comes from, and its project, when that session is
    the project's live router and not a side chat of it. Raises *refusal* otherwise, or
    ``require_coordination``'s refusal for a side chat.

    With *lead_only*, the session must instead be the Lead's own live session, whichever
    role the project routes events to.

    A *project* the caller has just loaded and checked active stands in for reading it again,
    and so does the gateway's *conversation* for the session, when it is that session and was
    read with all its labels.

    The session header must name the caller's verified session, and the runner token
    must be bound to that session's runner.
    """
    source_id = normalize_uuid(request.headers.get("X-Omnigent-Session-Id", ""))
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    sessions = factory.conversation_store
    if not source_id or source_id != caller.source_session_id or sessions is None:
        raise refusal
    # One read serves the runner, live-role and ancestry checks.
    source = (
        conversation
        if conversation is not None and conversation.id == source_id
        else sessions.get_conversation(
            source_id,
            label_keys=tuple(dict.fromkeys((*COORDINATION_LABEL_KEYS, *LIVE_IDENTITY_LABEL_KEYS))),
        )
    )
    if (
        source is None
        or not token
        or source.runner_id != token_bound_runner_id(token)
        or (
            ORCHESTRATION_SOURCE_HEADER in request.headers
            and normalize_uuid(request.headers[ORCHESTRATION_SOURCE_HEADER]) != source_id
        )
    ):
        raise refusal
    if project is None:
        project = factory.project(caller.project.id)
        if project is None or not factory.project_active(project):
            raise refusal
    return require_router_binding(
        factory,
        source,
        project,
        action=action,
        refusal=refusal,
        lead_only=lead_only,
        identities=identities,
    )


def require_router_binding(
    factory: FactoryRuntime,
    source: Conversation,
    project: Project,
    *,
    action: str,
    refusal: OmnigentError,
    lead_only: bool = False,
    identities: dict[str, ProjectIdentity | None] | None = None,
) -> tuple[Conversation, Project]:
    """Recheck live role authority after the source's transport identity was verified."""
    source_id = source.id
    if lead_only:
        lead = factory.identities.get_identity(project.id, LEAD_IDENTITY_UUID)
        router = (
            factory.live_identity_session(
                project,
                lead,
                read_only=True,
                conversation=source if source_id == lead.active_session_id else None,
            )
            if lead is not None
            else None
        )
    elif identities is not None:

        def identity(identity_id: str) -> ProjectIdentity | None:
            if identity_id not in identities:
                identities[identity_id] = factory.identities.get_identity(project.id, identity_id)
            return identities[identity_id]

        lead = identity(LEAD_IDENTITY_UUID)
        candidates = [LEAD_IDENTITY_UUID] if lead is not None else []
        settings = factory_settings(project.config)
        selected = settings.get(ROUTER_SETTING)
        if (
            lead is not None
            and isinstance(selected, str)
            and selected not in retired_identities(settings)
            and selected != LEAD_IDENTITY_UUID
            and identity(selected) is not None
        ):
            candidates.append(selected)
        selected_id = effective_router(settings, candidates)
        selected_identity = identities.get(selected_id) if selected_id else None
        router = (
            factory.read_live_identity_session(project, selected_identity, conversation=source)
            if selected_identity is not None
            else None
        )
    else:
        router = factory.live_router_session(project, conversation=source)
    if router is None or router.id != source_id:
        raise refusal
    factory.require_coordination(
        source_id, action, label_keys=COORDINATION_LABEL_KEYS, conversation=source
    )
    return source, project
