"""Keep agent requests within E.12.1's session scope while Factory is on.

Verified named calls always reach their source; token-only calls always reach
owned sessions bound to their token's runner. These checks precede project
resolution and the bounded runner scan. For any other session, an agent may
read it only if every filed session it speaks for may read it, and may change
it only inside their project. Own-session routes (MCP, policy checks, runner
reports, turn routing and recovery) need the agent's own session, or a call
from the runner that hosts the target.
Unfiled sources keep main's reach. Agents cannot file sessions or change any session's
runner_id while Factory is on. Their children inherit the parent's project.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from starlette.requests import HTTPConnection, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import factory_enabled
from omnigent.server.routes._agent_origin import (
    MAX_RUNNER_SESSIONS,
    _token_runner,
    is_agent_connection,
    resolve_agent_origin,
)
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
    hosted_ids: frozenset[str] = frozenset()
    unresolved: bool = False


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

    def _lineage(self, conversation: Any, cache: dict[str, Any]) -> list[Any] | None:
        """Return the chain of parent sessions, up to 32 levels, or None if the chain
        can't be followed to its root.
        """
        chain = [conversation]
        while chain[-1].parent_conversation_id:
            if len(chain) >= _MAX_LINEAGE:
                return None
            parent = self._get(chain[-1].parent_conversation_id, cache)
            if parent is None or any(parent.id == seen.id for seen in chain):
                return None
            chain.append(parent)
        return chain

    def _calling_sessions(self, connection: HTTPConnection, cache: dict[str, Any]) -> list[Any]:
        """The verified sessions an agent call speaks for; empty when no session is verified."""
        if ORCHESTRATION_SOURCE_HEADER not in connection.headers:
            try:
                runner_id = _token_runner(connection)
            except ValueError:
                return []
            if runner_id is None:
                return []
            bound = self._conversations.list_conversations_by_runner_id(
                runner_id, limit=MAX_RUNNER_SESSIONS + 1
            )
            if len(bound) > MAX_RUNNER_SESSIONS:
                return []
            return [session for session in bound if self._runner_hosts(connection, session)]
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
        sessions = [self._get(session_id, cache) for session_id in sorted(origin.session_ids)]
        if not sessions and origin.missing is not None:
            # The stored root owner can still verify the source's identity when
            # its parent chain cannot be followed far enough to check its project.
            source = self._get(
                (connection.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip(), cache
            )
            if source is not None and self._verified_target(connection, source):
                return [source]
        return [session for session in sessions if session is not None]

    def source(
        self, connection: HTTPConnection, cache: dict[str, Any] | None = None
    ) -> AgentSource | None:
        """The calling agent's verified sessions and projects.

        ``None`` when the scope doesn't apply: the call carries no runner headers,
        ``factory`` is off for the caller, or the agent's sessions aren't in any
        project. Checks the headers and the flag before any query.
        """
        if not agent_scope_enabled(connection):
            return None
        cache = {} if cache is None else cache
        sessions = self._calling_sessions(connection, cache)
        if not sessions:
            return AgentSource(())
        filed = []
        for session in sessions:
            lineage = self._lineage(session, cache)
            if lineage is None:
                return AgentSource((), unresolved=True)
            project = next((item.project_id for item in lineage if item.project_id), None)
            filed.append((session.id, project))
        if not any(project for _, project in filed):
            return None
        hosted_ids = (
            frozenset(session.id for session in sessions)
            if ORCHESTRATION_SOURCE_HEADER not in connection.headers
            else frozenset()
        )
        return AgentSource(tuple(filed), hosted_ids=hosted_ids)

    def hidden(
        self,
        target: Any,
        source: AgentSource,
        cache: dict[str, Any] | None = None,
        *,
        changes_session: bool = False,
    ) -> bool:
        """Whether any of the agent's sessions refuses *target*.

        Access refuses targets filed in another project unless the session started
        them. Changes require the target to be in the source's project, including
        targets the source started. Unfiled sources keep main's reach.
        """
        if source.unresolved:
            return True
        if not changes_session and target.id in source.hosted_ids:
            return False
        cache = {} if cache is None else cache
        lineage = self._lineage(target, cache)
        if lineage is None:
            return True
        project = next((item.project_id for item in lineage if item.project_id), None)
        if not project and not changes_session:
            return False
        if changes_session:
            return not source.sessions or any(
                own_project is not None and own_project != project
                for _, own_project in source.sessions
            )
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
        return {
            conv.id
            for conv in conversations
            if not self._own_target(connection, conv) and self.hidden(conv, source, cache)
        }

    def project_for_session(self, session_id: str) -> str | None:
        """Return the parent's project. If its parent chain can't be followed, raise
        instead of treating it as unfiled.
        """
        cache: dict[str, Any] = {}
        parent = self._get(session_id, cache)
        if parent is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        lineage = self._lineage(parent, cache)
        if lineage is None:
            raise OmnigentError(
                "This session's parent chain couldn't be checked, so the request is refused.",
                code=ErrorCode.FORBIDDEN,
            )
        return next((item.project_id for item in lineage if item.project_id), None)

    def _verified_target(self, connection: HTTPConnection, target: Any) -> bool:
        """Check the tunnel token, that the target is bound to that runner, and
        that the caller owns the target's root session.
        """
        from omnigent.server.routes._auth_helpers import is_session_owner

        try:
            runner_id = _token_runner(connection)
        except ValueError:
            return False
        if (
            not target.runner_id
            or (runner_id is not None and target.runner_id != runner_id)
            or (runner_id is None and ORCHESTRATION_SOURCE_HEADER not in connection.headers)
            or (
                RUNNER_TUNNEL_TOKEN_HEADER not in connection.headers
                and target.runner_id.startswith("runner_token_")
            )
        ):
            return False
        owner = self._auth_provider.get_user_id(connection) if self._auth_provider else None
        if owner == RESERVED_USER_LOCAL:
            return True
        return is_session_owner(
            owner,
            target,
            auth_provider=self._auth_provider,
            permission_store=self._permission_store,
        )

    def _own_target(self, connection: HTTPConnection, target: Any) -> bool:
        """Check verified identity before resolving any session's project."""
        if ORCHESTRATION_SOURCE_HEADER not in connection.headers:
            return self._runner_hosts(connection, target)
        source_id = normalize_uuid(
            (connection.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        )
        return source_id == target.id and self._verified_target(connection, target)

    def _runner_hosts(self, connection: HTTPConnection, target: Any) -> bool:
        """Return whether a token-only request verifies the target's bound runner
        and the caller owns the target's stored root. No session list or parent
        walk is needed.
        """
        return ORCHESTRATION_SOURCE_HEADER not in connection.headers and self._verified_target(
            connection, target
        )

    def require_session(
        self,
        connection: HTTPConnection,
        session_id: str,
        *,
        changes_session: bool = False,
        own_session: bool = False,
    ) -> None:
        """Check identity first, then read reach, then permission for the operation."""
        cache: dict[str, Any] = {}
        target = self._get(session_id, cache)
        if target is not None and self._own_target(connection, target):
            return
        source = self.source(connection, cache)
        if source is None or target is None:
            return
        if self.hidden(target, source, cache):
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        if own_session or (
            changes_session and self.hidden(target, source, cache, changes_session=True)
        ):
            self._require_read_permission(connection, target)
            raise OmnigentError(
                "This agent cannot perform this operation on that session.",
                code=ErrorCode.FORBIDDEN,
            )

    def _require_read_permission(self, connection: HTTPConnection, target: Any) -> None:
        """Do not reveal a target through a refusal when main would hide it."""
        from omnigent.server.auth import LEVEL_READ
        from omnigent.server.permissions import check_session_access

        if self._permission_store is not None and self._auth_provider is not None:
            if not check_session_access(
                self._auth_provider.get_user_id(connection),
                target.id,
                LEVEL_READ,
                self._permission_store,
                self._conversations,
                target,
            ):
                raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)

    def require_readable_session(self, connection: HTTPConnection, session_id: str) -> None:
        """Check scope and normal read permission before filing or rebinding is refused."""
        self.require_session(connection, session_id)
        target = self._get(session_id, {})
        if target is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        self._require_read_permission(connection, target)

    def require_events(
        self, connection: HTTPConnection, session_id: str, event_types: tuple[str, ...]
    ) -> None:
        """Allow the runner's declared reports; check every other event as a change
        to the target.
        """
        from omnigent.server.routes._sessions.common import (
            _EXTERNAL_BTW_DISMISS_TYPE,
            _RUNNER_SESSION_EVENT_TYPES,
        )

        report_types = _RUNNER_SESSION_EVENT_TYPES | {_EXTERNAL_BTW_DISMISS_TYPE}
        self.require_session(
            connection,
            session_id,
            changes_session=True,
            own_session=any(event_type in report_types for event_type in event_types),
        )

    def require_nesting_project(self, session_id: str, parent_id: str | None) -> None:
        """Prevent nesting from changing an agent's effective project, including unnesting."""
        target = self._get(session_id, {})
        if target is None:
            return
        current = self.project_for_session(session_id)
        destination = self.project_for_session(parent_id) if parent_id else target.project_id
        if current != destination:
            raise OmnigentError(
                "Only people may change a session's project", code=ErrorCode.FORBIDDEN
            )

    def dependency(self) -> Callable[[HTTPConnection], Awaitable[None]]:
        """Apply the scope to every route that names a session."""

        async def refuse_other_project_session(connection: HTTPConnection) -> None:
            session_id = connection.path_params.get("session_id") or connection.path_params.get(
                "source_id"
            )
            if not isinstance(session_id, str) or not agent_scope_enabled(connection):
                return
            if (
                isinstance(connection, Request)
                and connection.method == "POST"
                and connection.url.path.endswith("/events")
            ):
                body = await connection.json()
                events = body if isinstance(body, list) else [body]
                for event in events:
                    if (
                        not isinstance(event, dict)
                        or event.get("type") != "external_session_superseded"
                    ):
                        continue
                    data = event.get("data")
                    target_id = (
                        data.get("target_conversation_id") if isinstance(data, dict) else None
                    )
                    if isinstance(target_id, str):
                        # Superseding changes the source, but only reads the target.
                        await require_session_in_agent_scope(connection, target_id.strip())
                # Authorize every entry before the first event can have side effects.
                event_types = tuple(
                    event["type"]
                    if isinstance(event, dict) and isinstance(event.get("type"), str)
                    else ""
                    for event in events
                )
                await require_session_events_in_agent_scope(connection, session_id, event_types)
                return

            method = connection.scope.get("method")
            path = connection.url.path
            changes_session = method not in {"GET", "HEAD"}
            own_session = method == "POST" and any(
                path.endswith(suffix)
                for suffix in (
                    "/mcp",
                    "/policies/evaluate",
                    "/hooks/route-turn",
                    "/recovery/admit",
                )
            )
            if method == "PATCH" and isinstance(connection, Request):
                try:
                    body = await connection.json()
                except ValueError:
                    body = None
                if (
                    isinstance(body, dict)
                    and {"runner_id", "project_id", "nest_source_id"} & body.keys()
                ):
                    await asyncio.to_thread(self.require_readable_session, connection, session_id)
                if isinstance(body, dict) and "project_id" in body:
                    raise OmnigentError(
                        "Only people may change a session's project", code=ErrorCode.FORBIDDEN
                    )
                if isinstance(body, dict) and "nest_source_id" in body:
                    if isinstance(body["nest_source_id"], str):
                        await asyncio.to_thread(
                            self.require_readable_session, connection, body["nest_source_id"]
                        )
                    await asyncio.to_thread(
                        self.require_nesting_project, session_id, body["nest_source_id"]
                    )
            if (
                method == "POST"
                and path.endswith("/browser/action_request")
                and isinstance(connection, Request)
            ):
                body = await connection.json()
                changes_session = not isinstance(body, dict) or body.get("action") not in (
                    "snapshot",
                    "screenshot",
                )
            elif method == "POST" and "/workspace/" in path:
                from omnigent.host.workspace_methods import (
                    NON_PULL_REQUEST_METHODS,
                    WORKSPACE_METHODS,
                )

                method_name = connection.path_params.get("method", "")
                description = WORKSPACE_METHODS.get(method_name)
                changes_session = description is None or not (
                    description.no_side_effects or method_name in NON_PULL_REQUEST_METHODS
                )
            elif connection.scope["type"] == "websocket" and path.endswith("/attach"):
                changes_session = connection.query_params.get(
                    "read_only", "false"
                ).lower() not in {
                    "1",
                    "on",
                    "t",
                    "true",
                    "y",
                    "yes",
                }
            try:
                await require_session_in_agent_scope(
                    connection,
                    session_id,
                    changes_session=changes_session,
                    own_session=own_session,
                )
            except OmnigentError as exc:
                if connection.scope["type"] == "websocket":
                    from starlette.exceptions import WebSocketException

                    raise WebSocketException(code=1008, reason=exc.message) from exc
                raise

        return refuse_other_project_session


async def require_session_in_agent_scope(
    connection: HTTPConnection,
    session_id: str,
    *,
    changes_session: bool = False,
    own_session: bool = False,
) -> None:
    """Check a secondary session id before reading it or changing state."""
    if not agent_scope_enabled(connection):
        return
    await asyncio.to_thread(
        connection.app.state.agent_session_scope.require_session,
        connection,
        session_id,
        changes_session=changes_session,
        own_session=own_session,
    )


async def require_session_events_in_agent_scope(
    connection: HTTPConnection, session_id: str, event_types: tuple[str, ...]
) -> None:
    """Check that the caller may send these events, either as reports from its runner
    or as changes.
    """
    if not agent_scope_enabled(connection):
        return
    await asyncio.to_thread(
        connection.app.state.agent_session_scope.require_events,
        connection,
        session_id,
        event_types,
    )


def agent_scope_enabled(connection: HTTPConnection) -> bool:
    """Whether the agent scope applies to this call, for both session access and
    project changes.
    """
    return is_agent_connection(connection) and factory_enabled(connection.app.state.feature_flags)


async def agent_project_for_create(
    connection: HTTPConnection,
    *,
    project_id: str | None,
    explicit: bool,
    parent_session_id: str | None,
) -> str | None:
    """Keep children in their parent's project and independent agents in their source project."""
    if not agent_scope_enabled(connection):
        return None
    if parent_session_id is not None:
        await require_session_in_agent_scope(connection, parent_session_id, changes_session=True)
        policy = connection.app.state.agent_session_scope
        try:
            parent_project = await asyncio.to_thread(policy.project_for_session, parent_session_id)
        except OmnigentError as exc:
            parent = await asyncio.to_thread(policy._get, parent_session_id, {})
            if (
                exc.code == ErrorCode.FORBIDDEN
                and not explicit
                and parent is not None
                and await asyncio.to_thread(policy._runner_hosts, connection, parent)
            ):
                # A runner may create a child under a session it hosts even when
                # the parent chain is too long to follow. Without a project override,
                # the parent link keeps the child in the parent's project.
                return None
            raise
        if explicit and (project_id is None or project_id != parent_project):
            raise OmnigentError(
                "Child sessions must inherit their parent's project", code=ErrorCode.FORBIDDEN
            )
        return parent_project
    source = await asyncio.to_thread(connection.app.state.agent_session_scope.source, connection)
    if source is None:
        return None
    projects = {project for _, project in source.sessions if project is not None}
    if (
        source.unresolved
        or not source.sessions
        or len(projects) > 1
        or (explicit and projects and project_id not in projects)
    ):
        raise OmnigentError(
            "Agents must create independent sessions in their source project",
            code=ErrorCode.FORBIDDEN,
        )
    return next(iter(projects), None)
