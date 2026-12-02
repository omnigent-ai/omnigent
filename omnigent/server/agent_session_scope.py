"""Keep an agent's session reach inside its own project while Factory is on.

With the ``factory`` feature on for the caller, projects can be shared, so a person
may open sessions in projects that aren't theirs. Their agents can't: an agent call
that reaches a session filed in a different project, to read, copy or change it,
gets the same 404 as a session the person can't see. This doesn't apply to sessions
the agent started, wherever they're filed; to sessions outside any project; to agents
whose own sessions are outside any project; or to session messages, which keep their
own same-owner rule.

An agent call is one carrying a runner's headers. The sessions it speaks for are
the ones :func:`~omnigent.server.routes._agent_origin.resolve_agent_origin` verifies.
A request that carries only a runner token may speak for several sessions. A session
is refused if any one of those sessions would refuse it. An agent call with no
verified session, or whose runner hosts too many sessions to check, fails closed: it
reaches only unfiled sessions.

A call with no runner headers is the person's own and is unaffected. With
``factory`` off, nothing here runs a query, and an agent can reach every session its
person can.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from starlette.requests import HTTPConnection

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.feature_flags import factory_enabled
from omnigent.server.routes._agent_origin import is_agent_connection, resolve_agent_origin
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.util.uuid import normalize_uuid

# The maximum number of ancestors followed when finding the project a session belongs to.
_MAX_LINEAGE = 32


@dataclass(frozen=True)
class AgentSource:
    """The verified sessions an agent call speaks for, each with its project.

    Empty for an agent call with no verified session, which then reaches only
    unfiled sessions.
    """

    #: ``(session id, project id)`` per verified session; the project is ``None``
    #: for an unfiled session.
    sessions: tuple[tuple[str, str | None], ...]


class AgentSessionScope:
    """Decides which sessions an agent call may reach while Factory is on."""

    def __init__(
        self,
        conversations: ConversationStore,
        *,
        permission_store: PermissionStore | None,
        auth_provider: AuthProvider | None,
    ) -> None:
        self._conversations = conversations
        self._permission_store = permission_store
        self._auth_provider = auth_provider

    def _get(self, session_id: str | None, cache: dict[str, Any]) -> Any | None:
        normalized = normalize_uuid(session_id) if session_id else None
        if not normalized:
            return None
        if normalized not in cache:
            cache[normalized] = self._conversations.get_conversation(normalized)
        return cache[normalized]

    def _lineage(self, conversation: Any, cache: dict[str, Any]) -> list[Any]:
        """The session and its ancestors, nearest first."""
        chain = [conversation]
        while len(chain) < _MAX_LINEAGE and chain[-1].parent_conversation_id:
            parent = self._get(chain[-1].parent_conversation_id, cache)
            if parent is None or any(parent.id == seen.id for seen in chain):
                break
            chain.append(parent)
        return chain

    def _project_of(self, conversation: Any, cache: dict[str, Any]) -> str | None:
        return next(
            (item.project_id for item in self._lineage(conversation, cache) if item.project_id),
            None,
        )

    def _calling_sessions(self, connection: HTTPConnection, cache: dict[str, Any]) -> list[Any]:
        """The verified sessions an agent call speaks for; empty when no session is verified."""
        origin = resolve_agent_origin(
            connection,
            owner=(
                self._auth_provider.get_user_id(connection)
                if self._auth_provider is not None
                else None
            ),
            auth_provider=self._auth_provider,
            conversation_store=self._conversations,
            permission_store=self._permission_store,
        )
        if origin.overflow:
            # A runner with too many sessions to check is treated as restricted.
            return []
        sessions = (self._get(session_id, cache) for session_id in sorted(origin.session_ids))
        return [session for session in sessions if session is not None]

    def source(
        self, connection: HTTPConnection, cache: dict[str, Any] | None = None
    ) -> AgentSource | None:
        """The calling agent's verified sessions and projects.

        ``None`` when the scope doesn't apply: the call carries no runner headers,
        ``factory`` is off for the caller, or the agent's sessions aren't in any
        project. Checks the headers and the flag before any query.
        """
        if not is_agent_connection(connection) or not factory_enabled(
            connection.app.state.feature_flags
        ):
            return None
        cache = {} if cache is None else cache
        sessions = self._calling_sessions(connection, cache)
        if not sessions:
            return AgentSource(())
        filed = tuple((session.id, self._project_of(session, cache)) for session in sessions)
        if not any(project for _, project in filed):
            return None
        return AgentSource(filed)

    def hidden(
        self, target: Any, source: AgentSource, cache: dict[str, Any] | None = None
    ) -> bool:
        """Whether any of the agent's sessions refuses *target*.

        A session refuses a target filed in a project other than its own, unless the
        session started it. With no verified session, every filed target is refused.
        """
        if source.sessions and all(
            project in (None, target.project_id) for _, project in source.sessions
        ):
            return False
        cache = {} if cache is None else cache
        lineage = self._lineage(target, cache)
        project = next((item.project_id for item in lineage if item.project_id), None)
        if not project:
            return False
        started_by = {item.id for item in lineage} | {
            (item.labels or {}).get(CREATED_BY_SESSION_LABEL_KEY) for item in lineage
        }
        return not source.sessions or any(
            own_project is not None and own_project != project and session_id not in started_by
            for session_id, own_project in source.sessions
        )

    def hidden_ids(self, connection: HTTPConnection, conversations: list[Any]) -> set[str]:
        """Ids among *conversations* the calling agent may not see; empty when the scope
        doesn't apply."""
        cache: dict[str, Any] = {}
        source = self.source(connection, cache)
        if source is None:
            return set()
        return {conv.id for conv in conversations if self.hidden(conv, source, cache)}

    def dependency(self) -> Callable[[HTTPConnection], Awaitable[None]]:
        """An app-wide dependency that refuses an agent's request for a session in another
        project."""

        def refused(connection: HTTPConnection, session_id: str) -> bool:
            cache: dict[str, Any] = {}
            source = self.source(connection, cache)
            if source is None:
                return False
            target = self._get(session_id, cache)
            return target is not None and self.hidden(target, source, cache)

        async def refuse_other_project_session(connection: HTTPConnection) -> None:
            # ``source_id`` is the session a fork copies.
            session_id = connection.path_params.get("session_id") or connection.path_params.get(
                "source_id"
            )
            if not isinstance(session_id, str) or not is_agent_connection(connection):
                return
            if connection.scope.get("method") == "POST" and connection.url.path.endswith(
                "/events"
            ):
                # Session messages keep their own same-owner rule.
                return
            if await asyncio.to_thread(refused, connection, session_id):
                raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)

        return refuse_other_project_session
