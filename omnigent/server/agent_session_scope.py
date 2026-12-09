"""Keep an agent's session reach inside its own project.

While Factory is enabled, named calls act as their verified source session. Token-only
calls are runner infrastructure: a runner may operate on its caller-owned, bound sessions
without an origin-list lookup. Other targets must satisfy every verified filed origin.
With Factory off, an agent call that reaches a session filed in another project, and
didn't start it, gets the same 404 as a session the person can't see. Sessions outside
any project, agents outside any project, and session messages (which keep their own
same-owner rule) are unaffected. The scope only removes reach; each route still enforces
its ordinary permissions.

A verified Otto request (see ``assistant_source``) reaches only the projects its owner
owns, and unfiled sessions as any unfiled agent does. On ``/projects/{project_id}/…`` it
changes only a project its owner owns, Factory on or off; reads keep each route's rule.
Its forks and scheduled tasks stay within those projects too, with Factory off as well.

A project route (``/projects/{project_id}/…``) refuses an agent whose session is filed in
another project, on either board. The routes agents use across projects on purpose
(intake, Lead messages and board reads) keep their own rules.

With Factory off, a filed agent (one whose session, or the session that started it, is in a
project) can't create a session in another project or under a session there, nor move or nest
a session into another project, nor move one that lives in another project. It also can't fork
a session filed in another project, and its scheduled tasks must name its own project or a
session there. An unfiled agent is unchanged. A named source session that doesn't verify (see
``resolve_agent_origin``) confines the call as its runner token's sessions do. With no such
sessions, the call reaches no project and no filed session.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from starlette.requests import HTTPConnection, Request

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.assistant_sessions import assistant_owner_id, assistant_sessions
from omnigent.server.assistant_source import (
    assistant_reaches_project,
    assistant_source,
    project_owner,
)
from omnigent.server.auth import LEVEL_READ, AuthProvider
from omnigent.server.feature_flags import factory_enabled
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._agent_origin import (
    is_agent_connection,
    resolve_agent_origin,
    runner_hosts_session,
)
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.project_store import ProjectStore
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, uuid_to_bytes

_MAX_LINEAGE = 32
_MAX_MUTATION_SUBTREE = 256
SESSION_SCOPE_LABEL_KEYS = (CREATED_BY_SESSION_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY)
_READ_METHODS = frozenset({"GET", "HEAD"})
SessionOperation = Literal["read", "change", "own"]
# Project routes an agent from another project calls on purpose. Intake and Lead messages
# need the target owned by or shared with the person; board reads need the target's owner
# to list the caller's project. Each route checks that itself.
_CROSS_PROJECT_ROUTES = frozenset({("POST", "/tickets/intake"), ("POST", "/lead-messages")})
_CROSS_PROJECT_READ_PATH = "/board-reads"


@dataclass(frozen=True)
class AgentSource:
    """Verified origins and their effective projects; empty means unverified.

    ``assistant_owner`` marks a verified Otto request. It has no filed origins, and
    reaches only the projects that owner owns.
    """

    sessions: tuple[tuple[str, str | None], ...]
    unresolved: bool = False
    assistant_owner: str | None = None


@dataclass(frozen=True)
class FiledOrigin:
    """A filed agent call's verified sessions and the projects they're filed in, Factory off.

    ``unverified`` marks a named source that didn't verify and had no runner-token sessions
    to stand in for it: the call reaches no project and no filed session.
    """

    session_ids: frozenset[str]
    projects: frozenset[str]
    unverified: bool = False


def agent_scope_enabled(connection: HTTPConnection) -> bool:
    """Whether this call needs agent scope, without querying session storage."""
    return is_agent_connection(connection) and factory_enabled(connection.app.state.feature_flags)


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


def _filed_project(conversations: ConversationStore, session: Any) -> str | None:
    """A session's project: its own, else its nearest ancestor's, else its creator's, in turn.

    A session an agent started takes that agent's project, so a worker with no filing of its
    own stays inside the project of the agent that started it.
    """
    seen: set[str] = set()
    current = session
    for _ in range(_MAX_LINEAGE):
        project = _project_of(_lineage(conversations, current))
        if project:
            return project
        seen.add(current.id)
        creator_id = (current.labels or {}).get(CREATED_BY_SESSION_LABEL_KEY)
        creator = _conversation(conversations, creator_id) if creator_id else None
        if creator is None or creator.id in seen:
            return None
        current = creator
    return None


def _runner_token_sessions(
    connection: HTTPConnection, conversations: ConversationStore
) -> list[Any]:
    """The sessions bound to the call's runner token; none without a token."""
    token = connection.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
    if not token:
        return []
    return list(conversations.list_conversations_by_runner_id(token_bound_runner_id(token)))


def hidden_from_agent(
    conversations: ConversationStore,
    target: Any,
    origin: FiledOrigin,
) -> bool:
    """Whether *target* is filed in another project and wasn't started by the calling agent.

    An unverified origin has no sessions or projects, so every filed target is hidden.
    """
    if target.project_id in origin.projects:
        return False
    lineage = _lineage(conversations, target)
    project = _filed_project(conversations, target)
    if not project or project in origin.projects:
        return False
    started_by_origin = any(
        item.id in origin.session_ids
        or (item.labels or {}).get(CREATED_BY_SESSION_LABEL_KEY) in origin.session_ids
        for item in lineage
    )
    return not started_by_origin


def _cross_project_by_design(connection: HTTPConnection) -> bool:
    """Whether the matched project route is one another project's agent calls on purpose."""
    template = getattr(connection.scope.get("route"), "path", "")
    _, found, rest = template.partition("/projects/{project_id}")
    if not found:
        return False
    method = connection.scope.get("method")
    if (method, rest) in _CROSS_PROJECT_ROUTES:
        return True
    return method in {"GET", "HEAD"} and (
        rest == _CROSS_PROJECT_READ_PATH or rest.startswith(_CROSS_PROJECT_READ_PATH + "/")
    )


def _source_header_malformed(connection: HTTPConnection) -> bool:
    """Whether the source header is present but not a session ID; the store can't look it up."""
    raw = connection.headers.get(ORCHESTRATION_SOURCE_HEADER)
    if raw is None:
        return False
    try:
        uuid_to_bytes(raw)
    except InvalidUuidError:
        return True
    return False


def _other_project_refusal() -> OmnigentError:
    return OmnigentError(
        "An agent can only use the project its session is filed in", code=ErrorCode.FORBIDDEN
    )


def _assistant_write_refusal() -> OmnigentError:
    return OmnigentError(
        "An agent can only change a project its owner owns", code=ErrorCode.FORBIDDEN
    )


def _unverified_project_refusal() -> OmnigentError:
    return OmnigentError(
        "An agent's session could not be verified for this project", code=ErrorCode.FORBIDDEN
    )


def _unfiled_automation_refusal() -> OmnigentError:
    return OmnigentError(
        "An agent's scheduled task must name its project or a session in it",
        code=ErrorCode.FORBIDDEN,
    )


class AgentSessionScope:
    """Decide session access, mutations and creation using one bounded policy."""

    def __init__(
        self,
        conversations: ConversationStore,
        *,
        permission_store: PermissionStore | None,
        auth_provider: AuthProvider | None,
        project_store: ProjectStore | None = None,
    ) -> None:
        self._conversations = conversations
        self._permission_store = permission_store
        self._auth_provider = auth_provider
        self._projects = project_store

    def _project_owner(self, project_id: str, cache: dict[str, Any]) -> str | None:
        """The owner of *project_id*, looked up once per request."""
        key = f"project_owner:{normalize_uuid(project_id)}"
        if key not in cache:
            cache[key] = project_owner(self._projects, project_id, self._auth_provider)
        return cache[key]

    def _owner(self, connection: HTTPConnection) -> str | None:
        if "agent_scope_owner" in connection.scope:
            return connection.scope["agent_scope_owner"]
        return self._auth_provider.get_user_id(connection) if self._auth_provider else None

    def _get(self, session_id: str | None, cache: dict[str, Any]) -> Any | None:
        normalized = normalize_uuid(session_id) if session_id else None
        if not normalized:
            return None
        if normalized not in cache:
            cache[normalized] = self._conversations.get_conversation(
                normalized, label_keys=SESSION_SCOPE_LABEL_KEYS
            )
        return cache[normalized]

    def _lineage(self, conversation: Any, cache: dict[str, Any]) -> list[Any] | None:
        """Return at most 32 ancestors, or None if the root cannot be reached."""
        chain = [conversation]
        while parent_id := (
            chain[-1].parent_conversation_id
            or getattr(chain[-1], "side_chat_parent_id", None)
            or (chain[-1].labels or {}).get(SIDE_CHAT_SOURCE_LABEL_KEY)
        ):
            if len(chain) >= _MAX_LINEAGE:
                return None
            parent = self._get(parent_id, cache)
            if parent is None or any(parent.id == seen.id for seen in chain):
                return None
            chain.append(parent)
        return chain

    def _calling_sessions(self, connection: HTTPConnection, cache: dict[str, Any]) -> list[Any]:
        origin = resolve_agent_origin(
            connection,
            owner=self._owner(connection),
            auth_provider=self._auth_provider,
            conversation_store=self._conversations,
            permission_store=self._permission_store,
        )
        if origin.overflow:
            return []
        return [
            session
            for session_id in sorted(origin.session_ids)
            if (session := self._get(session_id, cache)) is not None
        ]

    def source(
        self, connection: HTTPConnection, cache: dict[str, Any] | None = None
    ) -> AgentSource | None:
        """Return origins; None means a human, Factory off, or verified unfiled origins.

        A verified Otto request returns an :class:`AgentSource` with ``assistant_owner``.
        """
        if not agent_scope_enabled(connection):
            return None
        owner = assistant_source(connection)
        if owner is not None:
            return AgentSource((), assistant_owner=owner)
        return self._verified_source(connection, {} if cache is None else cache)

    def _verified_source(
        self, connection: HTTPConnection, cache: dict[str, Any]
    ) -> AgentSource | None:
        """The verified origins of an agent call, whatever Factory's flag; None if all unfiled."""
        sessions = self._calling_sessions(connection, cache)
        filed: list[tuple[str, str | None]] = []
        for session in sessions:
            lineage = self._lineage(session, cache)
            if lineage is None:
                return AgentSource((), unresolved=True)
            filed.append(
                (session.id, next((item.project_id for item in lineage if item.project_id), None))
            )
        if filed and all(project is None for _, project in filed):
            return None
        return AgentSource(tuple(filed))

    def _named_session(self, connection: HTTPConnection) -> Any | None:
        """The session a named source header verifies to, or ``None``."""
        if _source_header_malformed(connection):
            return None
        origin = resolve_agent_origin(
            connection,
            owner=self._owner(connection),
            auth_provider=self._auth_provider,
            conversation_store=self._conversations,
            permission_store=self._permission_store,
        )
        if origin.missing is not None or origin.overflow or len(origin.session_ids) != 1:
            return None
        (session_id,) = origin.session_ids
        return self._get(session_id, {})

    def filed_origin(self, connection: HTTPConnection) -> FiledOrigin | None:
        """The verified origin of an agent call, and the projects its sessions are filed in.

        ``None`` for a person or an unfiled agent, which nothing restricts. A named source
        session counts only when :func:`resolve_agent_origin` verifies it, as with Factory on.
        One that doesn't verify stands for nothing: the call then has the reach of its runner
        token's sessions, as if the header were left off. With no such sessions it's
        unverified. Without a source header, the runner token's sessions count, as before.
        """
        if not is_agent_connection(connection):
            return None
        if ORCHESTRATION_SOURCE_HEADER in connection.headers:
            named = self._named_session(connection)
            if named is not None:
                sessions = [named]
            else:
                sessions = _runner_token_sessions(connection, self._conversations)
                if not sessions:
                    return FiledOrigin(frozenset(), frozenset(), unverified=True)
        else:
            sessions = _runner_token_sessions(connection, self._conversations)
        projects = {
            project
            for session in sessions
            if (project := _filed_project(self._conversations, session))
        }
        if not projects:
            return None
        return FiledOrigin(frozenset(session.id for session in sessions), frozenset(projects))

    def project_refusal(self, connection: HTTPConnection, project_id: str) -> OmnigentError | None:
        """The error that refuses an agent's call to *project_id*'s routes, or ``None``.

        Every filed origin must be in that project, else 403. An origin that doesn't verify is
        refused too, as session routes refuse it, with Factory on or off. An agent with no filed
        origin is left alone.
        """
        target = normalize_uuid(project_id)
        if not agent_scope_enabled(connection):
            origin = self.filed_origin(connection)
            if origin is None:
                return None
            if origin.unverified:
                return _unverified_project_refusal()
            if all(project == target for project in origin.projects):
                return None
            return _other_project_refusal()
        if _source_header_malformed(connection):
            return _unverified_project_refusal()
        source = self._verified_source(connection, {})
        if source is None:
            return None
        if source.unresolved or not source.sessions:
            return _unverified_project_refusal()
        if all(project in (None, target) for _, project in source.sessions):
            return None
        return _other_project_refusal()

    def _refuse_factory_off_filing(self, origin: FiledOrigin, project_id: str | None) -> None:
        """Refuse filing a session into a project other than every filed origin's, Factory off.

        An unverified origin files nothing into a project.
        """
        if project_id is None:
            return
        if origin.unverified:
            raise _unverified_project_refusal()
        if not all(project == project_id for project in origin.projects):
            raise _other_project_refusal()

    def _refuse_assistant_filing(self, owner: str, project_ids: list[str | None]) -> None:
        """Refuse Otto filing into, or moving out of, a project its owner doesn't own."""
        for project_id in project_ids:
            if project_id and project_owner(self._projects, project_id, self._auth_provider) != (
                owner
            ):
                raise _assistant_write_refusal()

    def refuse_factory_off_create(
        self, connection: HTTPConnection, parent_id: str | None, project_id: str | None
    ) -> None:
        """Refuse a filed agent's create in, or under a session of, another project, Factory off.

        A parent the agent can't see gets the same 404 as a missing one. An origin that doesn't
        verify files nothing into a project. Unfiled agents and persons are left alone, except
        Otto, which files only into its owner's projects.
        """
        if not is_agent_connection(connection):
            return
        owner = assistant_source(connection)
        if owner is not None:
            parent = _conversation(self._conversations, parent_id) if parent_id else None
            parent_project = _filed_project(self._conversations, parent) if parent else None
            self._refuse_assistant_filing(owner, [parent_project, project_id])
            return
        origin = self.filed_origin(connection)
        if origin is None:
            return
        if parent_id:
            parent = _conversation(self._conversations, parent_id)
            if parent is not None:
                if hidden_from_agent(self._conversations, parent, origin):
                    raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
                self._refuse_factory_off_filing(
                    origin, _filed_project(self._conversations, parent)
                )
        self._refuse_factory_off_filing(origin, normalize_uuid(project_id) if project_id else None)

    def refuse_factory_off_move(
        self, connection: HTTPConnection, session_id: str, body: dict[str, Any]
    ) -> None:
        """Refuse a filed agent's PATCH that files a session outside its project, Factory off.

        ``project_id`` moves the session with its family, and ``nest_source_id`` takes the nest
        source's project. Unfiled agents are left alone, except Otto, which moves sessions only
        within the projects its owner owns.
        """
        target = _conversation(self._conversations, session_id)
        owner = assistant_source(connection)
        if owner is not None and target is not None:
            self._refuse_assistant_move(owner, target, body)
            return
        origin = self.filed_origin(connection)
        if origin is None or target is None:
            return
        if isinstance(body.get("project_id"), str):
            family = self._conversations.get_session_family(target.id) or [target]
            self._refuse_move_into(origin, family, normalize_uuid(body["project_id"]) or None)
        nest_source_id = body.get("nest_source_id")
        if isinstance(nest_source_id, str):
            nest_source = _conversation(self._conversations, nest_source_id)
            if nest_source is None or hidden_from_agent(self._conversations, nest_source, origin):
                raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
            self._refuse_move_into(origin, [target], nest_source.project_id)

    def _refuse_assistant_move(self, owner: str, target: Any, body: dict[str, Any]) -> None:
        """Otto moves or nests sessions only within the projects its owner owns, Factory off."""
        projects: list[str | None] = []
        if isinstance(body.get("project_id"), str):
            family = self._conversations.get_session_family(target.id) or [target]
            projects.append(normalize_uuid(body["project_id"]) or None)
            projects.extend(_filed_project(self._conversations, item) for item in family)
        nest_source_id = body.get("nest_source_id")
        if isinstance(nest_source_id, str):
            nest_source = _conversation(self._conversations, nest_source_id)
            if nest_source is None:
                raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
            projects.extend([nest_source.project_id, _filed_project(self._conversations, target)])
        self._refuse_assistant_filing(owner, projects)

    def _refuse_move_into(
        self,
        origin: FiledOrigin,
        sessions: list[Any],
        project_id: str | None,
    ) -> None:
        """Refuse moving *sessions* into *project_id* when it isn't the agent's own, Factory off.

        Unfiling (``None``) is not a move into another project, so it stays as it was. A session
        in another project can't be pulled into the agent's project either.
        """
        if project_id is not None:
            self._refuse_factory_off_filing(origin, project_id)
        for session in sessions:
            current = _filed_project(self._conversations, session)
            if current is None:
                continue
            if origin.unverified:
                raise _unverified_project_refusal()
            if current not in origin.projects:
                raise _other_project_refusal()

    def refuse_factory_off_automation(
        self, connection: HTTPConnection, session_id: str | None, project_id: str | None
    ) -> None:
        """Refuse a scheduled target outside the agent's project, Factory off.

        A filed agent's task must name its own project or a session filed there. A session it
        can't see gets the same 404 as elsewhere. An agent whose origin doesn't verify schedules
        nothing. Otto's task may name only its owner's projects and unfiled sessions. Persons and
        unfiled agents are left alone.
        """
        if not is_agent_connection(connection):
            return
        owner = assistant_source(connection)
        if owner is not None:
            self._refuse_assistant_automation(owner, session_id, project_id)
            return
        origin = self.filed_origin(connection)
        if origin is None:
            return
        target = self._automation_target(session_id)
        destination = normalize_uuid(project_id) or None
        if origin.unverified:
            if target is not None and hidden_from_agent(self._conversations, target, origin):
                raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
            raise _unverified_project_refusal()
        if session_id is None and destination is None:
            raise _unfiled_automation_refusal()
        if target is not None:
            if hidden_from_agent(self._conversations, target, origin):
                raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
            project = _filed_project(self._conversations, target)
            if project is None or any(own != project for own in origin.projects):
                raise _other_project_refusal()
        self._refuse_factory_off_filing(origin, destination)

    def _automation_target(self, session_id: str | None) -> Any | None:
        """The scheduled task's session, or ``None`` when it names none; missing is a 404."""
        target = _conversation(self._conversations, session_id)
        if session_id is not None and target is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        return target

    def _refuse_assistant_automation(
        self, owner: str, session_id: str | None, project_id: str | None
    ) -> None:
        """Otto's scheduled target stays in its owner's projects, and unfiled sessions."""
        target = self._automation_target(session_id)
        if target is not None:
            self._refuse_assistant_filing(owner, [_filed_project(self._conversations, target)])
        self._refuse_assistant_filing(owner, [normalize_uuid(project_id) or None])

    def _own_target(self, connection: HTTPConnection, target: Any, cache: dict[str, Any]) -> bool:
        if ORCHESTRATION_SOURCE_HEADER in connection.headers:
            if (
                normalize_uuid(connection.headers.get(ORCHESTRATION_SOURCE_HEADER, ""))
                != target.id
            ):
                return False
            # Resolve before ancestry, so a broken chain cannot block the source itself.
            return target.id in {
                session.id for session in self._calling_sessions(connection, cache)
            }
        return runner_hosts_session(
            connection,
            target,
            owner=self._owner(connection),
            auth_provider=self._auth_provider,
            conversation_store=self._conversations,
            permission_store=self._permission_store,
        )

    def hidden(
        self, target: Any, source: AgentSource, cache: dict[str, Any] | None = None
    ) -> bool:
        """Whether the target is unreadable under every filed origin's read rule."""
        if source.unresolved:
            return True
        cache = {} if cache is None else cache
        lineage = self._lineage(target, cache)
        if lineage is None:
            return True
        project = next((item.project_id for item in lineage if item.project_id), None)
        if project is None:
            return False
        if source.assistant_owner is not None:
            return self._project_owner(project, cache) != source.assistant_owner
        started_by = {item.id for item in lineage} | {
            (item.labels or {}).get(CREATED_BY_SESSION_LABEL_KEY) for item in lineage
        }
        return not source.sessions or any(
            own_project is not None and own_project != project and session_id not in started_by
            for session_id, own_project in source.sessions
        )

    def require(
        self, connection: HTTPConnection, session_id: str, operation: SessionOperation = "change"
    ) -> None:
        """Check a path or secondary session reference before any side effect."""
        if not agent_scope_enabled(connection):
            return
        cache: dict[str, Any] = {}
        target = self._get(session_id, cache)
        if target is not None and self._own_target(connection, target, cache):
            return
        source = self.source(connection, cache)
        if source is None:
            return
        if target is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        if self.hidden(target, source, cache):
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        if self._permission_store is not None and not check_session_access(
            self._owner(connection),
            target.id,
            LEVEL_READ,
            self._permission_store,
            self._conversations,
            conversation=target,
            label_keys=(),
        ):
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        if operation == "read":
            return
        if source.assistant_owner is not None:
            # hidden() already kept Otto to its owner's projects and to unfiled sessions.
            if operation == "own":
                raise OmnigentError(
                    "This agent cannot change that session", code=ErrorCode.FORBIDDEN
                )
            return
        lineage = self._lineage(target, cache)
        project = next((item.project_id for item in lineage or [] if item.project_id), None)
        if (
            operation == "own"
            or not project
            or not source.sessions
            or any(
                own_project is not None and own_project != project
                for _, own_project in source.sessions
            )
        ):
            raise OmnigentError("This agent cannot change that session", code=ErrorCode.FORBIDDEN)

    def require_subtree(self, connection: HTTPConnection, session_id: str) -> None:
        """Check every affected node before a scoped agent starts recursive deletion."""
        if not agent_scope_enabled(connection) or self.source(connection) is None:
            return
        seen = {session_id}
        pending = deque([session_id])
        while pending:
            parent_id = pending.popleft()
            self.require(connection, parent_id)
            remaining = _MAX_MUTATION_SUBTREE - len(seen)
            children = self._conversations.list_child_conversation_ids_page(
                parent_id, limit=remaining + 1
            )
            if len(children) > remaining or any(child_id in seen for child_id, _ in children):
                raise OmnigentError(
                    "The session subtree could not be fully authorized",
                    code=ErrorCode.FORBIDDEN,
                )
            for child_id, _ in children:
                seen.add(child_id)
                pending.append(child_id)

    def require_automation(
        self,
        connection: HTTPConnection,
        session_id: str | None,
        project_id: str | None = None,
        *,
        rrule: str | None = None,
    ) -> bool:
        """Scoped agents may schedule only a session whose scope can be checked."""
        source = self.source(connection)
        # Otto's unfiled automations are its owner's, so only filed agents are restricted.
        restricted = source is not None and source.assistant_owner is None
        if session_id is not None:
            self.require(connection, session_id)
        elif restricted:
            # Deferred creation has no persisted origin to enforce when the task fires.
            raise OmnigentError(
                "Project-scoped agents can only manage automations that continue a session",
                code=ErrorCode.FORBIDDEN,
            )

        if source is not None and project_id is not None:
            self.project_for_create(connection, None, project_id, True)
        if restricted and rrule is not None:
            from omnigent.server.scheduled.rrule import is_one_time_rule

            if not is_one_time_rule(rrule):
                raise OmnigentError(
                    "Project-scoped agents can only edit one-time automations "
                    "for an existing session; "
                    "ask the owner to manage recurring automations",
                    code=ErrorCode.FORBIDDEN,
                )
        return restricted

    def hidden_ids(self, connection: HTTPConnection, conversations: list[Any]) -> set[str]:
        if not agent_scope_enabled(connection):
            # With Factory off, a project agent still lists only its project and unfiled sessions.
            board_origin = self.filed_origin(connection)
            if board_origin is None:
                return set()
            return {
                conv.id
                for conv in conversations
                if hidden_from_agent(self._conversations, conv, board_origin)
            }
        cache: dict[str, Any] = {}
        source = self.source(connection, cache)
        if source is None:
            return set()
        return {
            conv.id
            for conv in conversations
            if not self._own_target(connection, conv, cache) and self.hidden(conv, source, cache)
        }

    def project_for_create(
        self,
        connection: HTTPConnection,
        parent_id: str | None,
        project_id: str | None,
        explicit_project: bool,
    ) -> str | None:
        """Resolve the creation project without allowing an agent to change its scope."""
        if not agent_scope_enabled(connection):
            self.refuse_factory_off_create(connection, parent_id, project_id)
            return project_id
        cache: dict[str, Any] = {}
        if parent_id:
            self.require(connection, parent_id, "change")
            parent = self._get(parent_id, cache)
            lineage = self._lineage(parent, cache) if parent else None
            if lineage is None:
                raise OmnigentError(
                    "The parent's project could not be checked", code=ErrorCode.FORBIDDEN
                )
            selected = next((item.project_id for item in lineage if item.project_id), None)
        else:
            source = self.source(connection, cache)
            if source is None:
                return project_id
            if source.assistant_owner is not None:
                if project_id is None or self._project_owner(project_id, cache) == (
                    source.assistant_owner
                ):
                    return project_id
                raise OmnigentError(
                    "An agent can only use a project its owner owns", code=ErrorCode.FORBIDDEN
                )
            projects = {project for _, project in source.sessions if project is not None}
            if source.unresolved or len(projects) != 1:
                raise OmnigentError(
                    "A single verified project is required", code=ErrorCode.FORBIDDEN
                )
            selected = projects.pop()
        if explicit_project and (project_id or None) != selected:
            raise OmnigentError(
                "Agent-created sessions stay in their source project", code=ErrorCode.FORBIDDEN
            )
        return selected

    def require_events(
        self, connection: HTTPConnection, session_id: str, events: Sequence[Any]
    ) -> None:
        """Authorize all event targets before any entry in a batch runs."""
        from omnigent.server.routes._sessions.common import _RUNNER_SESSION_EVENT_TYPES

        checked: set[tuple[str, SessionOperation]] = set()
        for event in events:
            event_type = event.type
            if event_type == "session_message" and self._replies_to_assistant(
                connection, session_id
            ):
                continue
            operation: SessionOperation = (
                "own"
                if event_type in _RUNNER_SESSION_EVENT_TYPES
                or event_type == "external_btw_dismiss"
                else "change"
            )
            checks = [(session_id, operation)]
            # A superseded report only redirects readers; it never changes its target.
            if event_type == "external_session_superseded":
                target = event.data.get("target_conversation_id")
                if isinstance(target, str):
                    checks.append((target, "read"))
            for target, operation in checks:
                if (target, operation) not in checked:
                    self.require(connection, target, operation)
                    checked.add((target, operation))

    def _replies_to_assistant(self, connection: HTTPConnection, session_id: str) -> bool:
        """Whether a scoped agent's session message for *session_id* is a reply to Otto.

        The route puts it in the owner's mailbox and never in Otto's session, so it needs
        no change access there. Only sessions Otto has written to may reply.

        :raises OmnigentError: The target is the caller's Otto, which hasn't written to
            the sending session.
        """
        cache: dict[str, Any] = {}
        target = self._get(session_id, cache)
        if target is None:
            return False
        app = connection.app
        owner = assistant_sessions(app).owner_of(target.id, include_former=True)
        mailbox = getattr(app.state, "assistant_mailbox", None)
        if (
            owner is None
            or mailbox is None
            or owner != assistant_owner_id(self._auth_provider, self._owner(connection))
        ):
            return False
        source = self.source(connection, cache)
        if source is None or source.unresolved or not source.sessions:
            return False
        senders = {sender_id for sender_id, _ in source.sessions}
        if mailbox.store.sent_to(owner, senders) != senders:
            raise OmnigentError(
                "A project's agent can message Otto only to reply to a message Otto sent it",
                code=ErrorCode.FORBIDDEN,
            )
        return True

    def assistant_write_refused(self, connection: HTTPConnection, project_id: str) -> bool:
        """Whether a verified Otto request would change a project its owner can't reach.

        On a project they reach, the route's own gate applies the owner's level.
        """
        if assistant_source(connection) is None:
            return False
        return not assistant_reaches_project(connection, project_id)

    def _hidden_from_filed_origin(self, connection: HTTPConnection, session_id: str) -> bool:
        """Whether a filed agent's call can't see *session_id*, with Factory off."""
        origin = self.filed_origin(connection)
        target = _conversation(self._conversations, session_id)
        return (
            origin is not None
            and target is not None
            and hidden_from_agent(self._conversations, target, origin)
        )

    def dependency(self) -> Callable[[HTTPConnection], Awaitable[None]]:
        async def refuse_factory_off_session(connection: HTTPConnection) -> None:
            # ``source_id`` is the session a fork copies.
            session_id = connection.path_params.get("session_id") or connection.path_params.get(
                "source_id"
            )
            if not isinstance(session_id, str):
                return
            if not is_agent_connection(connection):
                return
            path = connection.url.path
            if connection.scope.get("method") == "POST" and path.endswith("/events"):
                # Session messages keep their own same-owner rule.
                return
            if await asyncio.to_thread(self._hidden_from_filed_origin, connection, session_id):
                raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)

        async def refuse_assistant_shared_project_write(connection: HTTPConnection) -> None:
            # Otto changes only projects its owner can reach, at the owner's level there.
            project_id = connection.path_params.get("project_id")
            if (
                not isinstance(project_id, str)
                or connection.scope.get("method") in _READ_METHODS
                or ORCHESTRATION_SOURCE_HEADER not in connection.headers
            ):
                return
            if self._auth_provider is not None and self._owner(connection) is None:
                return  # Preserve the route's authentication response before scope lookup.
            if await asyncio.to_thread(self.assistant_write_refused, connection, project_id):
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)

        async def refuse_other_project_route(connection: HTTPConnection) -> None:
            project_id = connection.path_params.get("project_id")
            if not isinstance(project_id, str) or not is_agent_connection(connection):
                return
            if self._auth_provider is not None and self._owner(connection) is None:
                return  # Preserve the route's authentication response before scope lookup.
            if _cross_project_by_design(connection):
                return
            refusal = await asyncio.to_thread(self.project_refusal, connection, project_id)
            if refusal is not None:
                raise refusal

        async def refuse_factory_off_move(connection: HTTPConnection) -> None:
            session_id = connection.path_params.get("session_id")
            if not isinstance(session_id, str) or not is_agent_connection(connection):
                return
            if self._auth_provider is not None and self._owner(connection) is None:
                return  # Preserve the route's authentication response before scope lookup.
            path = connection.url.path
            if (
                connection.scope.get("method") != "PATCH"
                or not isinstance(connection, Request)
                or not path.rstrip("/").endswith(session_id)
            ):
                return
            try:
                body = await connection.json()
            except ValueError:
                return  # Leave malformed bodies to the route's request validation.
            if isinstance(body, dict) and {"project_id", "nest_source_id"}.intersection(body):
                await asyncio.to_thread(self.refuse_factory_off_move, connection, session_id, body)

        async def refuse_other_project_session(connection: HTTPConnection) -> None:
            await refuse_assistant_shared_project_write(connection)
            await refuse_other_project_route(connection)
            if not agent_scope_enabled(connection):
                await refuse_factory_off_session(connection)
                await refuse_factory_off_move(connection)
                return
            if self._auth_provider is not None and self._owner(connection) is None:
                return  # Preserve the route's authentication response before scope lookup.
            session_id = connection.path_params.get("session_id") or connection.path_params.get(
                "source_id"
            )
            if not isinstance(session_id, str):
                return
            path = connection.url.path
            method = connection.scope.get("method")
            if (
                method == "PATCH"
                and isinstance(connection, Request)
                and path.rstrip("/").endswith(session_id)
            ):
                try:
                    body = await connection.json()
                except ValueError:
                    return  # Leave malformed bodies to the route's request validation.
                if isinstance(body, dict) and {
                    "project_id",
                    "nest_source_id",
                    "runner_id",
                }.intersection(body):
                    await asyncio.to_thread(self.require, connection, session_id, "read")
                    raise OmnigentError(
                        "Agents cannot move or rebind sessions", code=ErrorCode.FORBIDDEN
                    )
            if method == "POST" and path.endswith("/events"):
                return  # Parsed events are authorized together by the handler.
            operation: SessionOperation = "read" if method in {"GET", "HEAD"} else "change"
            if method == "POST" and path.endswith(
                ("/mcp", "/policies/evaluate", "/hooks/route-turn", "/recovery/admit")
            ):
                operation = "own"
            elif connection.scope["type"] == "websocket":
                operation = (
                    "read"
                    if connection.query_params.get("read_only", "").lower()
                    in {"true", "1", "yes", "on"}
                    else "change"
                )
            elif method == "POST" and "/workspace/" in path:
                from omnigent.host.workspace_methods import (
                    NON_PULL_REQUEST_METHODS,
                    WORKSPACE_METHODS,
                )

                workspace_method = connection.path_params.get("method")
                described = (
                    WORKSPACE_METHODS.get(workspace_method)
                    if isinstance(workspace_method, str)
                    else None
                )
                if described and (
                    described.no_side_effects or workspace_method in NON_PULL_REQUEST_METHODS
                ):
                    operation = "read"
            elif (
                method == "POST"
                and path.endswith("/browser/action_request")
                and isinstance(connection, Request)
            ):
                try:
                    body = await connection.json()
                except ValueError:
                    return  # Leave malformed bodies to the route's request validation.
                if (
                    isinstance(body, dict)
                    and isinstance(body.get("action"), str)
                    and body["action"] in {"snapshot", "screenshot"}
                ):
                    operation = "read"
            await asyncio.to_thread(self.require, connection, session_id, operation)

        return refuse_other_project_session


async def visible_sessions(
    connection: HTTPConnection, rows: list[Conversation]
) -> list[Conversation]:
    """Filter child rows before any content lookup or response serialization."""
    if not agent_scope_enabled(connection):
        return rows
    hidden = await asyncio.to_thread(
        connection.app.state.agent_session_scope.hidden_ids, connection, rows
    )
    return [row for row in rows if row.id not in hidden]


async def require_session_scope(
    connection: Any, session_id: str, operation: SessionOperation = "change"
) -> None:
    """Apply the same policy to session IDs that are not in a route's path."""
    if agent_scope_enabled(connection):
        connection = _scope_connection(connection)
        await asyncio.to_thread(
            connection.app.state.agent_session_scope.require, connection, session_id, operation
        )


async def require_automation_scope(
    connection: HTTPConnection,
    session_id: str | None,
    project_id: str | None = None,
    *,
    rrule: str | None = None,
) -> bool:
    """Check a scheduled target, including tasks that would create a new session.

    With Factory off only the project and session rules apply, and the result stays False.
    """
    if agent_scope_enabled(connection):
        return await asyncio.to_thread(
            connection.app.state.agent_session_scope.require_automation,
            connection,
            session_id,
            project_id,
            rrule=rrule,
        )
    if is_agent_connection(connection):
        await asyncio.to_thread(
            connection.app.state.agent_session_scope.refuse_factory_off_automation,
            connection,
            session_id,
            project_id,
        )
    return False


async def scope_session_create(connection: HTTPConnection, body: Any) -> None:
    """Apply the creation rule to either JSON or multipart metadata."""
    if not is_agent_connection(connection):
        return
    explicit_project = "project_id" in body.model_fields_set
    selected = await asyncio.to_thread(
        connection.app.state.agent_session_scope.project_for_create,
        connection,
        body.parent_session_id or body.sibling_source_id,
        body.project_id,
        explicit_project,
    )
    if not agent_scope_enabled(connection):
        return  # Factory off refuses a foreign project and keeps the requested filing.
    body.project_id = selected
    if not explicit_project:
        # Execution children follow their parent's filing when it changes.
        if body.parent_session_id:
            body.project_id = None
        body.model_fields_set.discard("project_id")


def _scope_connection(context: Any) -> HTTPConnection:
    """Preserve an authenticated internal dispatch's identity for origin verification."""
    if isinstance(context, HTTPConnection):
        return context
    return HTTPConnection(
        {
            "type": "http",
            "app": context.app,
            "headers": context.headers.raw,
            "client": None,
            "agent_scope_owner": context.user_id,
            "agent_scope_runner_id": getattr(context, "runner_id", None),
        }
    )


async def require_session_events(connection: Any, session_id: str, events: Sequence[Any]) -> None:
    """Check parsed events at both the HTTP and internal dispatch boundaries."""
    if agent_scope_enabled(connection):
        connection = _scope_connection(connection)
        await asyncio.to_thread(
            connection.app.state.agent_session_scope.require_events, connection, session_id, events
        )
