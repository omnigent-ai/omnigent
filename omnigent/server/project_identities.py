"""Project identities: named persistent roles, each with one active session."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal

from omnigent.db.utils import shared_read_scope
from omnigent.entities.project_routing import LEAD_IDENTITY_ID, LEAD_NAME
from omnigent.server.auth import LEVEL_READ
from omnigent.server.permissions import acts_as_admin
from omnigent.server.routes._auth_helpers import accessible_loaded_sessions

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.entities.project import ProjectIdentity
    from omnigent.stores import ConversationStore, PermissionStore

IdentitySessionState = Literal["absent", "missing", "archived", "idle", "busy", "unavailable"]
# Built-in identity id for the project's Lead (``projects.main_session_id``); the
# id keeps its original name so stored routing, mentions and links stay valid.
ORCHESTRATOR_IDENTITY_ID = LEAD_IDENTITY_ID
# Live statuses meaning a turn is in flight; a new session must wait (single-tracked).
_BUSY_LIVE_STATUSES = frozenset({"running", "waiting"})


async def identity_session_state(
    project: Project,
    session_id: str | None,
    conversations: ConversationStore | None,
    permissions: PermissionStore | None,
    *,
    owner_is_admin: bool | None = None,
) -> IdentitySessionState:
    """Resolve the lifecycle of an identity's active session without changing it."""
    states = await identity_session_states(
        project, [session_id], conversations, permissions, owner_is_admin=owner_is_admin
    )
    return session_state_of(states, session_id)


async def identity_session_states(
    project: Project,
    session_ids: Sequence[str | None],
    conversations: ConversationStore | None,
    permissions: PermissionStore | None,
    *,
    owner_is_admin: bool | None = None,
) -> dict[str, IdentitySessionState]:
    """Resolve many identities' sessions at once: one batched read, one admin lookup.

    Keyed by session id; read a role's entry with :func:`session_state_of`.
    *owner_is_admin* is the project owner's admin check when the caller already made it.
    """
    if conversations is None or not any(session_id is not None for session_id in session_ids):
        return read_identity_session_states(project, session_ids, conversations, permissions)
    return await asyncio.to_thread(
        read_identity_session_states,
        project,
        session_ids,
        conversations,
        permissions,
        owner_is_admin=owner_is_admin,
    )


def read_identity_session_states(
    project: Project,
    session_ids: Sequence[str | None],
    conversations: ConversationStore | None,
    permissions: PermissionStore | None,
    *,
    owner_is_admin: bool | None = None,
) -> dict[str, IdentitySessionState]:
    """:func:`identity_session_states` for a worker thread, such as inside a shared read scope."""
    wanted = [session_id for session_id in session_ids if session_id is not None]
    if not wanted:
        return {}
    if conversations is None:
        return dict.fromkeys(wanted, "unavailable")
    return _identity_session_states(project, wanted, conversations, permissions, owner_is_admin)


def session_state_of(
    states: dict[str, IdentitySessionState], session_id: str | None
) -> IdentitySessionState:
    """One session's entry from :func:`identity_session_states`; no session is absent."""
    return "absent" if session_id is None else states[session_id]


def _identity_session_states(
    project: Project,
    session_ids: list[str],
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    owner_is_admin: bool | None,
) -> dict[str, IdentitySessionState]:
    owner = project.user_id
    # One pooled connection for the whole burst of reads.
    with shared_read_scope():
        rows = conversations.get_conversations(session_ids)
        if owner_is_admin is None and owner is not None and permissions is not None and rows:
            owner_is_admin = acts_as_admin(owner, permissions)
        in_project = [row for row in rows.values() if row.project_id == project.id]
        # The owner's access to every role's session, with the grants read in one batch.
        accessible = accessible_loaded_sessions(
            owner, in_project, LEVEL_READ, permissions, conversations, user_is_admin=owner_is_admin
        )
        return {
            session_id: _session_state(project, rows.get(session_id), accessible)
            for session_id in session_ids
        }


def _session_state(
    project: Project, conversation: Conversation | None, accessible: set[str]
) -> IdentitySessionState:
    if conversation is None:
        return "missing"
    if conversation.project_id != project.id:
        return "unavailable"
    if conversation.id not in accessible:
        return "unavailable"
    if conversation.archived:
        return "archived"
    return "busy" if conversation.live_status in _BUSY_LIVE_STATUSES else "idle"


def identity_response(identity: ProjectIdentity, state: IdentitySessionState) -> dict[str, Any]:
    """Serialize an identity for the project API."""
    return {
        "id": identity.id,
        "object": "project.identity",
        "project_id": identity.project_id,
        "name": identity.name,
        "builtin": False,
        "instructions": identity.instructions,
        "scope": identity.scope,
        "agent_id": identity.agent_id,
        "model": identity.model,
        "effort": identity.effort,
        "compact_tokens": identity.compact_tokens,
        "active_session_id": identity.active_session_id,
        "active_session_state": state,
        "created_by_session_id": identity.created_by_session_id,
        "project_agent_id": identity.project_agent_id,
        "created_at": identity.created_at,
        "updated_at": identity.updated_at,
    }


def orchestrator_identity_response(
    project: Project, state: IdentitySessionState | Literal["active"]
) -> dict[str, Any]:
    """The built-in Lead identity, backed by the project's main session.

    Its ``instructions`` are the owner's charter, which only the owner edits.
    """
    return {
        "id": ORCHESTRATOR_IDENTITY_ID,
        "object": "project.identity",
        "project_id": project.id,
        "name": LEAD_NAME,
        "builtin": True,
        "instructions": project.lead_charter or "",
        "agent_id": project.config.get("agent_id"),
        "model": project.config.get("model"),
        "effort": project.config.get("effort"),
        "active_session_id": project.main_session_id,
        "active_session_state": state,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }
