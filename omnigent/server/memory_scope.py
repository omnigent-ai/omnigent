"""Factory-scoped memory: the project or agent a memory tool call reads or writes.

A call with a ``scope`` runs in a Factory role's session. The server takes the
project, role and agent from that session's verified binding, never from the
request, and resolves exactly one owner. A call without a scope keeps using the
signed-in user's memory, and nothing here runs for it.

Writes and deletes need the session to be its role's active session, so a
session the role has moved on from can still read but not change memory.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.db.db_models import normalize_uuid
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.agent_rules import resolved_agent
from omnigent.server.session_orchestration import (
    require_bound_runner,
    require_private_bound_source,
)
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY, Conversation
from omnigent.stores.memory_store import ACTOR_TYPE_AGENT, ACTOR_TYPE_PROJECT, MemoryActor
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.factory.identities import ProjectIdentity
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.permission_store import PermissionStore

MEMORY_SCOPE_AGENT = ACTOR_TYPE_AGENT
MEMORY_SCOPE_PROJECT = ACTOR_TYPE_PROJECT
MEMORY_SCOPES = frozenset({MEMORY_SCOPE_AGENT, MEMORY_SCOPE_PROJECT})


def parse_memory_scope(raw: str) -> str:
    """
    Check a ``scope`` value a request set.

    :param raw: The requested scope; callers leave an omitted scope to the user's memory.
    :returns: *raw* unchanged when it names a scope.
    :raises OmnigentError: ``INVALID_INPUT`` for any other value.
    """
    if raw in MEMORY_SCOPES:
        return raw
    raise OmnigentError(
        "scope must be 'agent' or 'project' when set", code=ErrorCode.INVALID_INPUT
    )


def verified_memory_source(
    request: Request,
    user_id: str | None,
    session_id: str,
    *,
    conversations: ConversationStore | None,
    permissions: PermissionStore | None,
    factory: FactoryRuntime | None,
) -> Conversation:
    """
    Resolve *session_id* as a verified, runner-bound, owner-private Factory memory caller.

    Multi-user requests (``user_id`` set) delegate to
    :func:`~omnigent.server.session_orchestration.require_private_bound_source`
    with ``owner_private=True`` and additionally reject projects where
    :meth:`~omnigent.factory.runtime.FactoryRuntime.shares_input` holds.
    Single-user requests (``user_id is None``) load the session, refuse missing,
    archived or closed sessions, enforce the same runner-token binding via
    :func:`~omnigent.server.session_orchestration.require_bound_runner`, and
    reject projects with other editors.

    :raises OmnigentError: ``FORBIDDEN`` on any missing prerequisite or failed check.
    """
    if factory is None or conversations is None or not session_id.strip():
        raise OmnigentError(
            "Factory memory scopes need a Factory role's session", code=ErrorCode.FORBIDDEN
        )
    if user_id is not None:
        if permissions is None:
            raise OmnigentError(
                "Memory tool calls need session permissions on this server",
                code=ErrorCode.FORBIDDEN,
            )
        source = require_private_bound_source(
            request,
            user_id,
            conversations,
            permissions,
            session_id=session_id,
            owner_private=True,
        )
        if factory.shares_input(user_id, source):
            raise OmnigentError(
                "Sessions shared with edit access cannot use Factory memory",
                code=ErrorCode.FORBIDDEN,
            )
        return source

    normalized = normalize_uuid(session_id.strip())
    source = conversations.get_conversation(normalized) if normalized else None
    if source is None:
        raise OmnigentError("Session is not owned or available", code=ErrorCode.FORBIDDEN)
    current: Conversation | None = source
    seen: set[str] = set()
    while current is not None and current.id not in seen and len(seen) < 32:
        if current.archived or is_session_closed(current.labels, current.title):
            raise OmnigentError(
                f"Session {session_id} is closed or archived", code=ErrorCode.FORBIDDEN
            )
        seen.add(current.id)
        current = (
            conversations.get_conversation(current.parent_conversation_id)
            if current.parent_conversation_id is not None
            else None
        )
    require_bound_runner(request, source)
    if source.project_id is not None:
        project = factory.project(source.project_id)
        if project is not None and factory.project_has_other_editors(project):
            raise OmnigentError(
                "Sessions shared with edit access cannot use Factory memory",
                code=ErrorCode.FORBIDDEN,
            )
    return source


def factory_memory_actor(
    runtime: FactoryRuntime, source: Conversation, scope: str, *, writing: bool
) -> MemoryActor:
    """
    The one memory owner a Factory role's session may use for *scope*.

    :param runtime: The server's Factory runtime.
    :param source: The verified calling session, bound to its runner.
    :param scope: ``"agent"`` or ``"project"``, already checked by :func:`parse_memory_scope`.
    :param writing: Whether the call writes or deletes. Writes need the session to be
        its role's active session; reads only need the role binding.
    :returns: The project's or the role's agent's memory owner.
    :raises OmnigentError: ``FORBIDDEN`` for a regular session, a missing or stale
        binding, a non-Lead project write, or a role with no agent of its own. Each
        refusal happens before any store call, and none falls back to user memory.
    """
    if source.project_id is None:
        raise OmnigentError(
            "Factory memory scopes are only available to Factory role sessions",
            code=ErrorCode.FORBIDDEN,
        )
    project = runtime.project(source.project_id)
    if project is None or not runtime.project_active(project):
        raise OmnigentError("Factory is off for this session's project", code=ErrorCode.FORBIDDEN)
    identity = _calling_identity(runtime, source, project.id, writing=writing)
    if scope == MEMORY_SCOPE_PROJECT:
        if writing and not identity.is_lead:
            raise OmnigentError(
                "Only the project's Lead can change project memory", code=ErrorCode.FORBIDDEN
            )
        return MemoryActor(ACTOR_TYPE_PROJECT, project.id)
    # Only the role's own agent: the project default is shared by every role without one.
    agent = resolved_agent(runtime, project, identity.agent_id)
    if agent is None:
        raise OmnigentError(
            f"{identity.name} has no agent of its own, so it has no agent memory",
            code=ErrorCode.FORBIDDEN,
        )
    return MemoryActor(ACTOR_TYPE_AGENT, agent.id)


def _calling_identity(
    runtime: FactoryRuntime, source: Conversation, project_id: str, *, writing: bool
) -> ProjectIdentity:
    """The role *source* works as. Reads trust its label; writes need its active session."""
    if writing:
        identity_id = runtime.session_identity(source.id, project_id)
        if identity_id is None:
            raise OmnigentError(
                "Only the current session of a project role can change Factory memory",
                code=ErrorCode.FORBIDDEN,
            )
    else:
        identity_id = (source.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY)
    identity = runtime.identities.get_identity(project_id, identity_id) if identity_id else None
    if identity is None:
        raise OmnigentError(
            "Factory memory scopes need a session bound to a project role",
            code=ErrorCode.FORBIDDEN,
        )
    return identity
