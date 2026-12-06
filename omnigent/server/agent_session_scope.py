"""Keep an agent's session reach inside its own project.

A person can open any session of a project shared with them. Their agents can't:
an agent call (it names its calling session) that reaches a session filed in a
different project, to read, copy or change it, gets the same 404 as a session the
person can't see. Sessions the agent started, wherever they're filed, sessions
outside any project, agents outside any project, and session messages (which keep
their own same-owner rule) are unaffected. A calling-session header that isn't a
session ID is refused with 403, as ticket tools refuse it.

Control events (an interrupt, a stop, an approval, a prompt answer) are stricter, see
:func:`agent_control_refusal`: an agent sends them only to its own session and the
sessions it started, wherever they're filed. Runner reports (transcript, status,
settings) come only from the session's own runner; the events route checks that.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from starlette.requests import HTTPConnection

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, uuid_to_bytes

_MAX_LINEAGE = 32


def _conversation(conversations: ConversationStore, session_id: str | None) -> Any | None:
    normalized = normalize_uuid(session_id) if session_id else None
    return conversations.get_conversation(normalized) if normalized else None


def _lineage(conversations: ConversationStore, conversation: Any) -> list[Any]:
    """The session and its ancestors, nearest first."""
    chain = [conversation]
    while len(chain) < _MAX_LINEAGE and chain[-1].parent_conversation_id:
        parent = conversations.get_conversation(chain[-1].parent_conversation_id)
        if parent is None or any(parent.id == seen.id for seen in chain):
            break
        chain.append(parent)
    return chain


def _project_of(lineage: list[Any]) -> str | None:
    return next((item.project_id for item in lineage if item.project_id), None)


def _projects_of(conversations: ConversationStore, sessions: Sequence[Any]) -> list[str | None]:
    """Each session's ``_project_of(_lineage(...))``, read one level of parents at a time.

    A chain stops at its first project, and each level is one batched read, so the reads
    grow with the deepest chain rather than with the number of sessions.
    """
    projects: list[str | None] = [session.project_id or None for session in sessions]
    chains = {index: [session] for index, session in enumerate(sessions) if not session.project_id}
    while True:
        climbing = {
            index: chain
            for index, chain in chains.items()
            if len(chain) < _MAX_LINEAGE and chain[-1].parent_conversation_id
        }
        if not climbing:
            return projects
        parent_ids = list({chain[-1].parent_conversation_id for chain in climbing.values()})
        parents = conversations.get_conversations(parent_ids)
        chains = {}
        for index, chain in climbing.items():
            parent_id = chain[-1].parent_conversation_id
            parent = parents.get(parent_id)
            if parent is None:
                # A miss falls back to the single read, so a chain ends exactly where it did.
                parent = conversations.get_conversation(parent_id)
            if parent is None or any(parent.id == seen.id for seen in chain):
                continue
            if parent.project_id:
                projects[index] = parent.project_id
                continue
            chain.append(parent)
            chains[index] = chain


def is_agent_connection(connection: HTTPConnection) -> bool:
    """Whether an agent's runner made the call: it names a source session or carries a token."""
    return (
        ORCHESTRATION_SOURCE_HEADER in connection.headers
        or RUNNER_TUNNEL_TOKEN_HEADER in connection.headers
    )


def _named_source(connection: HTTPConnection) -> str | None:
    """The calling session the source header names, as bare hex; ``None`` when it names none.

    :raises OmnigentError: ``FORBIDDEN`` when the header isn't a session ID. It isn't read
        as missing, so a call can't drop to its runner token's sessions by garbling it.
    """
    raw = connection.headers.get(ORCHESTRATION_SOURCE_HEADER)
    if not raw:
        return None
    try:
        return uuid_to_bytes(raw).hex()
    except InvalidUuidError as exc:
        raise OmnigentError("Invalid calling session", code=ErrorCode.FORBIDDEN) from exc


def _calling_sessions(connection: HTTPConnection, conversations: ConversationStore) -> list[Any]:
    """The agent session a call names, else the sessions bound to its runner token."""
    source_id = _named_source(connection)
    named = conversations.get_conversation(source_id) if source_id else None
    if named is not None:
        return [named]
    token = connection.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
    if not token:
        return []
    return list(conversations.list_conversations_by_runner_id(token_bound_runner_id(token)))


def agent_source(
    connection: HTTPConnection, conversations: ConversationStore
) -> tuple[frozenset[str], frozenset[str]] | None:
    """The calling agent's sessions and their projects; ``None`` for a person or non-project agent.

    A call without a source header that carries a runner token counts as every session
    bound to that runner, so leaving the header off reaches no further.

    :raises OmnigentError: ``FORBIDDEN`` for a source header that isn't a session ID.
    """
    sessions = _calling_sessions(connection, conversations)
    projects = {project for project in _projects_of(conversations, sessions) if project}
    if not projects:
        return None
    return frozenset(session.id for session in sessions), frozenset(projects)


def hidden_from_agent(
    conversations: ConversationStore,
    target: Any,
    source: tuple[frozenset[str], frozenset[str]],
) -> bool:
    """Whether *target* is filed in another project and wasn't started by the calling agent."""
    source_ids, source_projects = source
    if target.project_id in source_projects:
        return False
    lineage = _lineage(conversations, target)
    project = target.project_id or _project_of(lineage)
    if not project or project in source_projects:
        return False
    return not _started_by(lineage, source_ids)


def _started_by(lineage: list[Any], source_ids: frozenset[str]) -> bool:
    """Whether a calling session is the target or one of its ancestors, or started one."""
    return any(
        item.id in source_ids
        or (item.labels or {}).get(CREATED_BY_SESSION_LABEL_KEY) in source_ids
        for item in lineage
    )


AGENT_CONTROL_REFUSAL = (
    "An agent can stop or steer only its own session and the sessions it started; "
    "a project's Lead stops its project's sessions with sys_session_interrupt"
)
AGENT_REPORT_REFUSAL = "Only a session's own runner reports its transcript and status"


def _verified_calling_sessions(
    connection: HTTPConnection, conversations: ConversationStore
) -> list[Any]:
    """The calling sessions, counting a named one only when the runner token is bound to it.

    A call naming a session that its runner token isn't bound to gets the token's own
    sessions instead, so naming another session reaches no further than naming none.
    """
    source_id = _named_source(connection)
    named = conversations.get_conversation(source_id) if source_id else None
    token = (connection.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if named is not None and (not token or named.runner_id == token_bound_runner_id(token)):
        return [named]
    if not token:
        return []
    return list(conversations.list_conversations_by_runner_id(token_bound_runner_id(token)))


def agent_control_refusal(
    connection: HTTPConnection, conversations: ConversationStore, target: Any
) -> OmnigentError | None:
    """Why an agent may not send a control event to *target*; ``None`` when it may.

    The target must be one of the caller's sessions, or a session one of them started
    (by lineage or ``created_by_session_id``). A session in another project is refused
    as not found, as other routes refuse it; any other session with a hint. The Lead's
    project-wide interrupt is checked by the caller, which has the project stores.

    :raises OmnigentError: ``FORBIDDEN`` for a calling-session header that isn't a
        session ID.
    """
    sessions = _verified_calling_sessions(connection, conversations)
    source_ids = frozenset(session.id for session in sessions)
    lineage = _lineage(conversations, target)
    if source_ids and _started_by(lineage, source_ids):
        return None
    project = target.project_id or _project_of(lineage)
    source_projects = {item for item in _projects_of(conversations, sessions) if item}
    if project and project not in source_projects:
        return OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
    return OmnigentError(AGENT_CONTROL_REFUSAL, code=ErrorCode.FORBIDDEN)


def agent_session_scope(conversations: ConversationStore):
    """An app-wide dependency refusing an agent's reach into another project's session."""

    def refused(connection: HTTPConnection, session_id: str) -> bool:
        source = agent_source(connection, conversations)
        if source is None:
            return False
        target = _conversation(conversations, session_id)
        return target is not None and hidden_from_agent(conversations, target, source)

    async def refuse_other_project_session(connection: HTTPConnection) -> None:
        # ``source_id`` is the session a fork copies.
        session_id = connection.path_params.get("session_id") or connection.path_params.get(
            "source_id"
        )
        if not isinstance(session_id, str):
            return
        if not is_agent_connection(connection):
            return
        if connection.scope.get("method") == "POST" and connection.url.path.endswith("/events"):
            # Session messages keep their own same-owner rule, and the route itself
            # checks control events with ``agent_control_refusal``.
            return
        if await asyncio.to_thread(refused, connection, session_id):
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)

    return refuse_other_project_session
