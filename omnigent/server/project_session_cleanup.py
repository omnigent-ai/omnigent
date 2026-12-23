"""Archive and detach families when the owner deletes a Factory project."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from fastapi import Request

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.session_orchestration import require_archive_outside_source_lineage
from omnigent.stores.conversation_store import ConversationStore


def require_family_in_project(
    members: list[Conversation],
    project_id: str,
    placements: Mapping[str, str | None] | None = None,
) -> None:
    if any(member.project_id != project_id for member in members) or (
        placements is not None and any(source != project_id for source in placements.values())
    ):
        raise OmnigentError(
            "Session family spans projects; turn Factory off for the project, "
            "then have an owner move or unfile the family's representative "
            "before retrying cleanup.",
            code=ErrorCode.CONFLICT,
            fields={"cleanup_code": "family_spans_projects"},
        )


async def archive_project_member(
    request: Request,
    user_id: str | None,
    project: Project,
    member: Conversation,
) -> None:
    if not await request.app.state.session_archive(
        request, user_id, member.id, cleanup_project=project
    ):
        raise OmnigentError("Session archive failed", code=ErrorCode.CONFLICT)


async def unfile_archived_project_family(
    project: Project,
    session_id: str,
    members: list[Conversation],
    conversation_store: ConversationStore,
) -> None:
    if not await asyncio.to_thread(
        conversation_store.set_conversation_project,
        members[0].id if members else session_id,
        None,
        expected_project_id=project.id,
        require_archived=True,
    ):
        raise OmnigentError("Session unfile failed", code=ErrorCode.CONFLICT)


async def preflight_project_family_archive(
    request: Request, members: list[Conversation], conversation_store: ConversationStore
) -> tuple[list[Conversation], WrongReplicaError | None]:
    """Return active members routable here and the first other host, before any writes."""
    from omnigent.server.routes.sessions.routes_core import (
        _require_archive_spares_source_runner,
        _require_archive_teardown_replica,
    )

    local = []
    remote = None
    for member in members:
        if member.archived:
            continue
        if request.headers.get(ORCHESTRATION_SOURCE_HEADER):
            await asyncio.to_thread(
                require_archive_outside_source_lineage, request, member.id, conversation_store
            )
            await _require_archive_spares_source_runner(request, member.id, conversation_store)
        try:
            await _require_archive_teardown_replica(request, member.id, conversation_store, member)
        except WrongReplicaError as error:
            remote = remote or error
        else:
            local.append(member)
    return local, remote
