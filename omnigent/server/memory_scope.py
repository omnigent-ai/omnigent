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

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.agent_rules import resolved_agent
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY, Conversation
from omnigent.stores.memory_store import ACTOR_TYPE_AGENT, ACTOR_TYPE_PROJECT, MemoryActor

if TYPE_CHECKING:
    from omnigent.factory.identities import ProjectIdentity
    from omnigent.factory.runtime import FactoryRuntime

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
