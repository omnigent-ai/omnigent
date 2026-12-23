"""Archive and detach families when the owner deletes a Factory project."""

from __future__ import annotations

import asyncio

from fastapi import Request

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.conversation_store import RETIRED_PROJECT_LABEL_KEY, ConversationStore


def require_family_in_project(members: list[Conversation], project_id: str) -> None:
    if any(member.project_id != project_id for member in members):
        raise OmnigentError(
            "Session family spans projects; turn Factory off for the project, "
            "then have an owner move or unfile the family's representative "
            "before retrying cleanup.",
            code=ErrorCode.CONFLICT,
            fields={"cleanup_code": "family_spans_projects"},
        )


async def archive_and_unfile_project_family(
    request: Request,
    user_id: str | None,
    project: Project,
    members: list[Conversation],
    conversation_store: ConversationStore,
) -> None:
    """Archive all selected members before detaching their family from the expected project."""
    for member in members:
        if not await request.app.state.session_archive(
            request, user_id, member.id, cleanup_project=project
        ):
            raise OmnigentError("Session archive failed", code=ErrorCode.CONFLICT)
    # Once all members are archived, the original member represents the family.
    if not await asyncio.to_thread(
        conversation_store.set_conversation_project,
        members[0].id,
        None,
        expected_project_id=project.id,
    ):
        raise OmnigentError("Session unfile failed", code=ErrorCode.CONFLICT)
    for member in members:
        await asyncio.to_thread(
            conversation_store.delete_label, member.id, RETIRED_PROJECT_LABEL_KEY
        )
