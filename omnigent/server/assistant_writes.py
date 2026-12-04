"""The writes Otto's ask-first tools make, as the owner's own Otto session.

The agent routes verify the caller is the owner's Otto session before any of these run. Each
write here takes only the fields its tool's schema names, and it creates or changes nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.requests import Request

from omnigent.entities.project import Project
from omnigent.errors import OmnigentError
from omnigent.server.assistant_messages import REQUESTED_BY_MAX_CHARS
from omnigent.server.assistant_write_limits import PROJECT_NAME_MAX_CHARS
from omnigent.server.project_main_session import create_initial_main_session
from omnigent.server.routes._sessions.helpers import announce_projects_changed
from omnigent.server.session_orchestration import require_named_source_private
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore


class AssistantProjectCreate(BaseModel):
    """The arguments of ``assistant_project_create``. ``requested_by`` is card text only."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=PROJECT_NAME_MAX_CHARS)
    requested_by: str | None = Field(default=None, max_length=REQUESTED_BY_MAX_CHARS)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        """Trim the name, and refuse one that is only whitespace."""
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("name must not be empty")
        return trimmed


async def create_owned_project(
    request: Request,
    user_id: str | None,
    name: str,
    *,
    project_store: ProjectStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> Project:
    """Create a project for *user_id* with its Lead, as ``POST /v1/projects`` does for a person.

    The Lead starts through the same session-create path. If the Lead can't start, the new
    project is removed again, so a failed create leaves nothing behind.

    :raises OmnigentError: ``ALREADY_EXISTS`` when the owner already has a project with this name.
    """
    await asyncio.to_thread(
        require_named_source_private, request, user_id, conversation_store, permission_store
    )
    project = await asyncio.to_thread(
        project_store.create, uuid.uuid4().hex, name, user_id, {}, None, description=None
    )
    try:
        project = await create_initial_main_session(
            request,
            project,
            projects=project_store,
            create_session=getattr(request.app.state, "project_session_create", None),
        )
    except Exception:
        with contextlib.suppress(OmnigentError):
            await asyncio.to_thread(
                project_store.delete, project.id, user_id=user_id, require_no_main=True
            )
        raise
    announce_projects_changed(user_id)
    return project


def project_create_response(project: Project) -> dict[str, Any]:
    """What Otto's project-create call returns: the new project's ids, not its name."""
    return {
        "object": "assistant.project",
        "id": project.id,
        "main_session_id": project.main_session_id,
    }
