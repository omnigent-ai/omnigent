"""Keep Factory agents in their projects while ordinary sessions coordinate.

Named calls act as their verified source session. Token-only calls are runner
infrastructure: a runner may operate on its caller-owned, bound sessions without
an origin-list lookup. Other targets must satisfy every verified filed origin.
The scope only removes reach; each route still enforces its ordinary permissions.
"""

from __future__ import annotations

import asyncio
from _thread import LockType
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched, islice
from threading import Lock
from time import monotonic
from typing import Any, Literal

from sqlalchemy.engine import make_url
from starlette.requests import HTTPConnection, Request

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.automation_permissions import (
    active_automation_project,
    automation_level_cap,
    may_manage_automation,
)
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.ask_only_mcp import PI_ASK_MCP_PATH_SUFFIX
from omnigent.server.auth import (
    CONNECTION_IDENTITY_KEY,
    LEVEL_MANAGE,
    LEVEL_READ,
    AuthProvider,
    ConnectionIdentity,
    UnifiedAuthProvider,
    auth_mode,
    authenticate_connection,
)
from omnigent.server.feature_flags import factory_may_be_enabled
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._agent_origin import (
    is_agent_connection,
    resolve_agent_origin,
    runner_hosts_session,
)
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.server.scheduled.harness_settings import SCHEDULED_PERMISSION_LABEL_KEYS
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    _D1_MAX_BOUND_PARAMETERS,
    _LABEL_KEY_BATCH_SIZE,
)
from omnigent.stores.project_store import factory_config_enabled
from omnigent.stores.project_store.access import MAX_LEVELS_BATCH
from omnigent.util.uuid import normalize_uuid

_MAX_LINEAGE = 32
_MAX_MUTATION_SUBTREE = 256
SESSION_SCOPE_LABEL_KEYS = (
    CREATED_BY_SESSION_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    _TURN_LEVEL_CAP_LABEL,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
)
AUTOMATION_SOURCE_LABEL_KEYS = (
    FORWARDED_INPUT_CAP_LABEL,
    *SESSION_SCOPE_LABEL_KEYS,
    *SCHEDULED_PERMISSION_LABEL_KEYS,
    WRAPPER_LABEL_KEY,
)
SessionOperation = Literal["read", "peer_message", "change", "fork", "own"]
# Where a request keeps its verified origin, and the projects resolved for it.
_ORIGIN_SCOPE_KEY = "omnigent.agent_scope_origin"
_SOURCE_SCOPE_KEY = "omnigent.agent_scope_source"
_SOURCE_ROWS_SCOPE_KEY = "omnigent.agent_scope_source_rows"
_EVENT_ANCESTRY_KEY = "omnigent.agent_event_ancestry"
_FORK_ANCESTRY_KEY = "omnigent.agent_fork_ancestry"
_STREAM_ACCOUNT_KEY = "omnigent.agent_stream_account"
_STREAM_ACCOUNT_TTL_S = 30.0


@dataclass
class _StreamAccount:
    lock: LockType = field(default_factory=Lock)
    identity: ConnectionIdentity | None = None
    read_at: float = 0.0


@dataclass(frozen=True)
class AgentSource:
    """Verified origins and their effective projects; empty means unverified."""

    sessions: tuple[tuple[str, str | None], ...]
    unresolved: bool = False


def agent_scope_enabled(connection: HTTPConnection) -> bool:
    """Whether this call needs agent scope, without querying session storage."""
    return is_agent_connection(connection) and factory_may_be_enabled(
        connection.app.state.feature_flags
    )


def lineage_parent_id(conversation: Any) -> str | None:
    """The session *conversation* was started from: its parent, or a side chat's source."""
    return (
        conversation.parent_conversation_id
        or getattr(conversation, "side_chat_parent_id", None)
        or (conversation.labels or {}).get(SIDE_CHAT_SOURCE_LABEL_KEY)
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

    def _owner(self, connection: HTTPConnection) -> str | None:
        if "agent_scope_owner" in connection.scope:
            return connection.scope["agent_scope_owner"]
        return self._auth_provider.get_user_id(connection) if self._auth_provider else None

    def _fresh_account_connection(self, connection: HTTPConnection) -> HTTPConnection:
        provider = self._auth_provider
        if (
            "agent_scope_owner" in connection.scope
            or not isinstance(provider, UnifiedAuthProvider)
            or auth_mode(provider) != "accounts"
        ):
            return connection
        scope = {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in dict(connection.scope).items()
            if key != CONNECTION_IDENTITY_KEY
        }
        view = HTTPConnection(scope)
        entry = connection.scope.setdefault(_STREAM_ACCOUNT_KEY, _StreamAccount())
        # Stream checks share one read window, including concurrent worker calls.
        with entry.lock:
            now = monotonic()
            if entry.identity is None or (
                entry.identity.user_id is not None and now - entry.read_at >= _STREAM_ACCOUNT_TTL_S
            ):
                identity = authenticate_connection(provider, view)
                entry.identity = identity
                entry.read_at = now
            scope[CONNECTION_IDENTITY_KEY] = entry.identity
        return view

    def _get(
        self,
        session_id: str | None,
        cache: dict[str, Any],
        *,
        label_keys: tuple[str, ...] = SESSION_SCOPE_LABEL_KEYS,
    ) -> Any | None:
        normalized = normalize_uuid(session_id) if session_id else None
        if not normalized:
            return None
        if normalized not in cache:
            cache[normalized] = self._conversations.get_conversation(
                normalized, label_keys=label_keys
            )
        return cache[normalized]

    def _lineage(
        self,
        conversation: Any,
        cache: dict[str, Any],
        *,
        label_keys: tuple[str, ...] = SESSION_SCOPE_LABEL_KEYS,
    ) -> list[Any] | None:
        """Return at most 32 ancestors, or None if the root cannot be reached."""
        chain = [conversation]
        while parent_id := lineage_parent_id(chain[-1]):
            if len(chain) >= _MAX_LINEAGE:
                return None
            parent = self._get(parent_id, cache, label_keys=label_keys)
            if parent is None or any(parent.id == seen.id for seen in chain):
                return None
            chain.append(parent)
        return chain

    def inherited_level_cap(
        self,
        session_id: str,
        *,
        loaded: Conversation | None = None,
        cache: dict[str, Any] | None = None,
        loaded_rows: dict[str, Any] | None = None,
    ) -> int | None:
        """Keep the lowest ancestry cap; unresolved ancestry permits only Viewer access.

        Call only while forwarded caps are enabled. Reuse a source already read with
        both immutable and forwarded cap labels. Cached rows need those labels too.
        Copy reusable lineage rows into *loaded_rows* without changing the input cache.
        """
        from omnigent.server.factory_turn_cap import effective_level_cap

        # The cap walk reads at most 32 sessions, including its source.
        cache = {} if cache is None else dict(islice(cache.items(), _MAX_LINEAGE))
        # Ownership reads can be keyed by a noncanonical parent ID.
        cache.update({normalize_uuid(key) or key: row for key, row in cache.items()})
        label_keys = (*SESSION_SCOPE_LABEL_KEYS, FORWARDED_INPUT_CAP_LABEL)
        source = (
            loaded if loaded is not None else self._get(session_id, cache, label_keys=label_keys)
        )
        if loaded is not None:
            cache[normalize_uuid(loaded.id) or loaded.id] = loaded
        lineage = (
            self._lineage(source, cache, label_keys=label_keys) if source is not None else None
        )
        if loaded_rows is not None:
            loaded_rows.update(cache)
        if lineage is None:
            return LEVEL_READ
        caps = [
            cap
            for session in lineage
            if (cap := effective_level_cap(session.labels, forwarded=True)) is not None
        ]
        return min(caps) if caps else None

    def filed_project(
        self, session_id: str, *, loaded: Any = None, cache: dict[str, Any] | None = None
    ) -> tuple[bool, str | None]:
        """Return whether *session_id*'s parents resolve, and the nearest project filing it.

        *loaded* and *cache* reuse rows already read with the lineage labels.
        """
        cache = {} if cache is None else cache
        session = loaded if loaded is not None else self._get(session_id, cache)
        lineage = self._lineage(session, cache) if session is not None else None
        if lineage is None:
            return False, None
        return True, next((item.project_id for item in lineage if item.project_id), None)

    def filed_projects(
        self, session_ids: set[str], *, cache: dict[str, Any]
    ) -> dict[str, tuple[bool, str | None]]:
        """Resolve a candidate page's filings in at most 32 bounded ancestry levels."""
        batch_size = _LABEL_KEY_BATCH_SIZE // len(SESSION_SCOPE_LABEL_KEYS)
        locations = (
            self._conversations.storage_location,
            self._conversations.conversation_storage_location,
        )
        if any(
            location and make_url(location).get_backend_name() == "cloudflare_d1"
            for location in locations
        ):
            # Label reads also bind the workspace and each requested label key.
            batch_size = min(
                batch_size, _D1_MAX_BOUND_PARAMETERS - 1 - len(SESSION_SCOPE_LABEL_KEYS)
            )
        normalized = {session_id: normalize_uuid(session_id) for session_id in session_ids}
        frontier = {session_id for session_id in normalized.values() if session_id is not None}
        for _ in range(_MAX_LINEAGE):
            if not frontier:
                break
            for chunk in batched(sorted(frontier - cache.keys()), batch_size):
                missing = [session_id for session_id in chunk if session_id not in cache]
                if not missing:
                    continue
                loaded = self._conversations.get_conversations(
                    missing, label_keys=SESSION_SCOPE_LABEL_KEYS
                )
                cache.update((session_id, loaded.get(session_id)) for session_id in missing)
            frontier = {
                parent
                for session_id in frontier
                if (session := cache.get(session_id)) is not None
                if (
                    parent := (
                        session.parent_conversation_id
                        or getattr(session, "side_chat_parent_id", None)
                        or (session.labels or {}).get(SIDE_CHAT_SOURCE_LABEL_KEY)
                    )
                )
            }
        return {
            session_id: self.filed_project(key, cache=cache) if key else (False, None)
            for session_id, key in normalized.items()
        }

    def _calling_sessions(
        self, connection: HTTPConnection, cache: dict[str, Any], *, fresh: bool = False
    ) -> list[Any]:
        # An HTTP request verifies its origin once, as it resolves its projects once.
        keep = connection.scope.get("type") == "http" and not fresh
        origin = connection.scope.get(_ORIGIN_SCOPE_KEY) if keep else None
        if origin is None and keep:
            origin = getattr(connection.state, "verified_agent_origin", None)
        if origin is None:
            origin = resolve_agent_origin(
                connection,
                owner=self._owner(connection),
                auth_provider=self._auth_provider,
                conversation_store=self._conversations,
                permission_store=self._permission_store,
            )
        if keep:
            connection.scope[_ORIGIN_SCOPE_KEY] = origin
        if origin.overflow:
            return []
        if (
            getattr(connection.state, "verified_agent_origin", None) is origin
            and origin.source is not None
        ):
            cache[origin.source.id] = origin.source
        return [
            session
            for session_id in sorted(origin.session_ids)
            if (session := self._get(session_id, cache)) is not None
        ]

    def source(
        self,
        connection: HTTPConnection,
        cache: dict[str, Any] | None = None,
        *,
        fresh: bool = False,
        include_unfiled: bool = False,
    ) -> AgentSource | None:
        """Return origins; None means a human, Factory off, or verified unfiled origins.

        HTTP handlers reuse origins, including unfiled ones. Stream events request fresh
        origins, as WebSockets do, since filing can change while a connection is open.
        Set include_unfiled to retain verified origins that have no project.
        A supplied cache receives the resolved origin rows, including on a cached call.
        """
        if not agent_scope_enabled(connection):
            return None
        keep = connection.scope.get("type") == "http" and not fresh
        if keep and _SOURCE_SCOPE_KEY in connection.scope:
            result = connection.scope[_SOURCE_SCOPE_KEY]
            if cache is not None:
                for session_id, session in connection.scope[_SOURCE_ROWS_SCOPE_KEY].items():
                    cache.setdefault(session_id, session)
        else:
            cache = {} if cache is None else cache
            result = self._source(connection, cache, fresh=fresh)
            if keep:
                connection.scope[_SOURCE_SCOPE_KEY] = result
                connection.scope[_SOURCE_ROWS_SCOPE_KEY] = {
                    session_id: cache[session_id] for session_id, _ in result.sessions
                }
        if (
            not include_unfiled
            and result.sessions
            and all(project is None for _, project in result.sessions)
        ):
            return None
        return result

    def _source(
        self, connection: HTTPConnection, cache: dict[str, Any], *, fresh: bool = False
    ) -> AgentSource:
        sessions = self._calling_sessions(connection, cache, fresh=fresh)
        label_keys = SESSION_SCOPE_LABEL_KEYS
        if getattr(connection.state, "_creation_cap_ancestry", None) is cache:
            label_keys = (*label_keys, FORWARDED_INPUT_CAP_LABEL)
        filed: list[tuple[str, str | None]] = []
        for session in sessions:
            cache.setdefault(session.id, session)
            lineage = self._lineage(session, cache, label_keys=label_keys)
            if lineage is None:
                return AgentSource((), unresolved=True)
            filed.append(
                (session.id, next((item.project_id for item in lineage if item.project_id), None))
            )
        return AgentSource(tuple(filed))

    def _own_target(
        self,
        connection: HTTPConnection,
        target: Any,
        cache: dict[str, Any],
        *,
        fresh: bool = False,
    ) -> bool:
        if ORCHESTRATION_SOURCE_HEADER in connection.headers:
            if (
                normalize_uuid(connection.headers.get(ORCHESTRATION_SOURCE_HEADER, ""))
                != target.id
            ):
                return False
            # Resolve before ancestry, so a broken chain cannot block the source itself.
            verified = target.id in {
                session.id for session in self._calling_sessions(connection, cache, fresh=fresh)
            }
            if verified:
                connection.state.verified_policy_source_id = target.id
            return verified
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
        started_by = {item.id for item in lineage} | {
            (item.labels or {}).get(CREATED_BY_SESSION_LABEL_KEY) for item in lineage
        }
        if project is None:
            # Filed agents reach an unfiled session only if every filed origin started it.
            filed_ids = [session_id for session_id, own in source.sessions if own is not None]
            return bool(filed_ids) and not all(
                session_id in started_by for session_id in filed_ids
            )
        return not source.sessions or any(
            own_project is not None and own_project != project and session_id not in started_by
            for session_id, own_project in source.sessions
        )

    def _ordinary_projects(
        self,
        connection: HTTPConnection,
        project_ids: set[str],
        *,
        fresh: bool = False,
        allow_missing: set[str] | None = None,
    ) -> set[str]:
        """Classify project IDs once per request without granting project access."""
        if self._projects is None:
            return set()
        # Missing projects stay distinct for the fork-only unfiled fallback.
        cache: dict[str, bool | None] = (
            connection.scope.setdefault("agent_scope_ordinary_projects", {})
            if connection.scope.get("type") == "http" and not fresh
            else {}
        )
        for chunk in batched(sorted(project_ids - cache.keys()), MAX_LEVELS_BATCH):
            projects = self._projects.get_for_access(chunk)
            cache.update(
                (
                    project_id,
                    not factory_config_enabled(projects[project_id].config)
                    if project_id in projects
                    else None,
                )
                for project_id in chunk
            )
        return {
            project_id
            for project_id in project_ids
            if cache[project_id] is True
            or (
                allow_missing is not None
                and project_id in allow_missing
                and cache[project_id] is None
            )
        }

    def ordinary_scope(
        self,
        connection: HTTPConnection,
        source: AgentSource,
        *destinations: str | None,
        allow_missing: bool = False,
    ) -> bool:
        """Whether all verified origins and destinations are unfiled or ordinary."""
        if source.unresolved or not source.sessions:
            return False
        origin_projects = {project for _, project in source.sessions if project is not None}
        ids = origin_projects | {project for project in destinations if project is not None}
        classified = connection.scope.get("agent_scope_ordinary_projects", {})
        if any(classified.get(project) is False for project in ids):
            return False
        return ids <= self._ordinary_projects(
            connection, ids, allow_missing=ids - origin_projects if allow_missing else None
        )

    def ordinary_fork(
        self, connection: HTTPConnection, target: Any, cache: dict[str, Any] | None = None
    ) -> bool:
        """Use ordinary fork filing for resolved origins without a verified Factory project."""
        if not agent_scope_enabled(connection):
            return True
        cache = connection.scope.get(_FORK_ANCESTRY_KEY, {}) if cache is None else cache
        source = self.source(connection, cache, include_unfiled=True)
        lineage = self._lineage(target, cache)
        if source is None or lineage is None:
            return False
        project = next((item.project_id for item in lineage if item.project_id), None)
        return self.ordinary_scope(connection, source, project, allow_missing=True)

    def _ordinary_peers(
        self,
        connection: HTTPConnection,
        source: AgentSource,
        targets: Sequence[Any],
        cache: dict[str, Any],
        *,
        fresh: bool = False,
    ) -> set[str]:
        """Classify a page of peers without one project read per session."""
        if not targets or not source.sessions or source.unresolved or self._projects is None:
            return set()
        origins = {project for _, project in source.sessions if project is not None}
        filings: dict[str, str | None] = {}
        for target in targets:
            lineage = self._lineage(target, cache)
            if lineage is None:
                continue
            project = next((item.project_id for item in lineage if item.project_id), None)
            if project is None or origins != {project}:
                filings[target.id] = project
        if not filings:
            return set()

        ids = origins | {project for project in filings.values() if project is not None}
        ordinary = self._ordinary_projects(connection, ids, fresh=fresh)
        if not origins <= ordinary:
            return set()
        return {key for key, project in filings.items() if project is None or project in ordinary}

    def require(
        self,
        connection: HTTPConnection,
        session_id: str,
        operation: SessionOperation = "change",
        *,
        fresh_source: bool = False,
        cache: dict[str, Any] | None = None,
    ) -> None:
        """Check a path or secondary session reference before any side effect.

        *cache* holds the rows a caller's other checks in this request read or will read.
        """
        if not agent_scope_enabled(connection):
            return
        if fresh_source:
            connection = self._fresh_account_connection(connection)
        ancestry = connection.scope.get(_EVENT_ANCESTRY_KEY)
        if cache is None:
            cache = {} if ancestry is None else ancestry
        if operation == "fork" and connection.scope.get("type") == "http":
            connection.scope[_FORK_ANCESTRY_KEY] = cache
        target = self._get(session_id, cache)
        if target is not None and self._own_target(connection, target, cache, fresh=fresh_source):
            return
        source = self.source(connection, cache, fresh=fresh_source)
        if source is None:
            return
        if target is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        if operation == "fork":
            peer = self.ordinary_fork(connection, target, cache)
        elif operation == "own":
            # A runner's reports follow its other requests when nothing involved uses Factory.
            lineage = self._lineage(target, cache)
            peer = lineage is not None and self.ordinary_scope(
                connection,
                source,
                next((item.project_id for item in lineage if item.project_id), None),
            )
        else:
            peer = target.id in self._ordinary_peers(
                connection, source, [target], cache, fresh=fresh_source
            )
        if not peer and self.hidden(target, source, cache):
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        if self._permission_store is not None and not check_session_access(
            self._owner(connection),
            target.id,
            LEVEL_READ,
            self._permission_store,
            self._conversations,
            conversation=target,
            label_keys=(),
            ancestry=ancestry,
        ):
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)
        if operation == "read" or peer:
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
        session_mode: str | None = None,
        agent_id: str | None = None,
        source_session_id: str | None = None,
        automation_project: Any = None,
        existing_target: bool = False,
        load_session: Callable[[str], Conversation | None] | None = None,
        cache: dict[str, Any] | None = None,
    ) -> bool:
        """Scoped agents may schedule only a session whose scope can be checked."""
        if cache is None:
            cache = connection.scope.get(_EVENT_ANCESTRY_KEY)
        cache = {} if cache is None else cache

        def require_target(target_id: str) -> None:
            if load_session is not None:
                cache[normalize_uuid(target_id) or target_id] = load_session(target_id)
            self.require(connection, target_id, cache=cache)

        if automation_project is not None and not connection.app.state.factory.enabled_for(
            automation_project.user_id
        ):
            automation_project = None
        if session_mode is not None:
            origin = getattr(connection.state, "verified_agent_origin", None)
            source = origin.source if origin is not None else None
            if (
                automation_project is not None
                and source is not None
                and source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
                and connection.app.state.factory.enabled_for(self._owner(connection))
            ):
                from omnigent.server.auth import LEVEL_EDIT
                from omnigent.server.mcp_identity import mcp_policy_actor

                actor = mcp_policy_actor(connection, source, self._owner(connection))
                cap = automation_level_cap(source, actor)
                if cap is not None and cap < LEVEL_EDIT:
                    raise OmnigentError(
                        "This input cannot change automations; "
                        "ask the owner to manage this automation directly",
                        code=ErrorCode.FORBIDDEN,
                    )
                target = {
                    "session_id": session_id,
                    "project_id": project_id,
                    "session_mode": session_mode,
                    "agent_id": agent_id,
                    "source_session_id": source_session_id,
                }
                copied_source = None
                current_role = False
                if automation_project is not None:
                    if session_id is not None:
                        require_target(session_id)
                        if project_id is None:
                            picked = (
                                source if session_id == source.id else self._get(session_id, cache)
                            )
                            target["project_id"] = picked.project_id if picked else None
                    elif (
                        session_mode == "new"
                        and agent_id == source.agent_id
                        and not may_manage_automation(
                            source,
                            target,
                            active_project_id=automation_project.id,
                            verified=True,
                            actor=actor,
                        )
                    ):
                        if source_session_id is not None and source_session_id != source.id:
                            copied_source = (
                                load_session(source_session_id)
                                if load_session is not None
                                else self._conversations.get_conversation(
                                    source_session_id, label_keys=(PROJECT_IDENTITY_LABEL_KEY,)
                                )
                            )
                        if not existing_target and may_manage_automation(
                            source,
                            target,
                            active_project_id=automation_project.id,
                            verified=True,
                            current_role=True,
                            copied_source=copied_source,
                            actor=actor,
                        ):
                            identity = connection.app.state.factory.identities.get_identity(
                                source.project_id, source.labels[PROJECT_IDENTITY_LABEL_KEY]
                            )
                            current_role = (
                                identity is not None and identity.active_session_id == source.id
                            )
                if may_manage_automation(
                    source,
                    target,
                    active_project_id=getattr(automation_project, "id", None),
                    verified=True,
                    current_role=current_role,
                    copied_source=copied_source,
                    existing_target=existing_target,
                    actor=actor,
                ):
                    return True
        scope_source = self.source(connection, cache)
        restricted = scope_source is not None
        if session_id is not None:
            require_target(session_id)
        if scope_source is not None:
            picked = self._get(session_id, cache)
            lineage = self._lineage(picked, cache) if picked is not None else None
            if session_id is None or lineage is not None:
                filed = next((item.project_id for item in lineage or [] if item.project_id), None)
                restricted = not self.ordinary_scope(connection, scope_source, project_id, filed)
        if session_id is None and restricted:
            # Deferred creation has no persisted origin to enforce when the task fires.
            raise OmnigentError(
                "Project-scoped agents can only manage automations that continue a session",
                code=ErrorCode.FORBIDDEN,
            )

        if restricted and project_id is not None:
            self.project_for_create(connection, None, project_id, True)
        if restricted and rrule is not None:
            from omnigent.server.scheduled.rrule import is_one_time_rule

            if not is_one_time_rule(rrule) and not (
                session_id is not None
                and self._manages_session_project(connection, session_id, cache=cache)
            ):
                raise OmnigentError(
                    "Project-scoped agents can only edit one-time automations "
                    "for an existing session; "
                    "ask the owner to manage recurring automations",
                    code=ErrorCode.FORBIDDEN,
                )
        return restricted

    def automation_origin(self, connection: HTTPConnection, *, fresh: bool = False) -> Any:
        """Reuse the named source projection; token-only calls gain no new authority."""
        origin = getattr(connection.state, "verified_agent_origin", None)
        if (origin is None or fresh) and agent_scope_enabled(connection):
            cached = (
                connection.scope.get(_ORIGIN_SCOPE_KEY)
                if connection.scope.get("type") == "http" and not fresh
                else None
            )
            if cached is None:
                origin = resolve_agent_origin(
                    connection,
                    owner=self._owner(connection),
                    auth_provider=self._auth_provider,
                    conversation_store=self._conversations,
                    permission_store=self._permission_store,
                    extra_label_keys=AUTOMATION_SOURCE_LABEL_KEYS,
                )
            else:
                origin = cached
                if origin.source is not None:
                    origin = replace(
                        origin,
                        source=self._conversations.get_conversation(
                            origin.source.id, label_keys=AUTOMATION_SOURCE_LABEL_KEYS
                        ),
                    )
            connection.state.verified_agent_origin = origin
            if fresh:
                connection.scope.pop(_SOURCE_SCOPE_KEY, None)
        if origin is not None and connection.scope.get("type") == "http":
            connection.scope[_ORIGIN_SCOPE_KEY] = origin
        return origin

    def automation_project(
        self, connection: HTTPConnection, project: Any = None, *, fresh: bool = False
    ) -> Any:
        """The verified named source's live project, shared by a route's checks."""
        factory = getattr(connection.app.state, "factory", None)
        if factory is None or not factory.may_be_enabled():
            return None
        origin = self.automation_origin(connection)
        if fresh:
            if (
                origin is None
                or origin.source is None
                or not origin.source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
            ):
                return project
            origin = self.automation_origin(connection, fresh=True)
            project = None
        if origin is None or origin.source is None:
            return None
        source = origin.source
        if source.project_id is None:
            resolved, project_id = self.filed_project(source.id, loaded=source)
            if not resolved:
                return None
            source = replace(source, project_id=project_id)
        if source.project_id is None:
            return None
        if project is None or project.id != source.project_id:
            project = factory.project(source.project_id, refresh_gate=False)
        if project is None:
            return None
        if connection.scope.get("type") == "http":
            connection.scope.setdefault("agent_scope_ordinary_projects", {})[
                project.id
            ] = not factory_config_enabled(project.config)
        return active_automation_project(
            factory,
            source,
            project,
        )

    def _manages_session_project(
        self, connection: HTTPConnection, session_id: str, *, cache: dict[str, Any] | None = None
    ) -> bool:
        """Whether the agent's named source session has Manager level in *session_id*'s project."""
        from omnigent.factory.access import agent_caller
        from omnigent.server.factory_turn_cap import effective_level_cap
        from omnigent.server.factory_turn_cap import enabled as forwarded_caps_enabled

        factory = getattr(connection.app.state, "factory", None)
        # A token-only call may speak for several sessions, so only a named source counts.
        if factory is None or ORCHESTRATION_SOURCE_HEADER not in connection.headers:
            return False
        cache = {} if cache is None else cache
        target = self._get(session_id, cache)
        lineage = self._lineage(target, cache) if target is not None else None
        project_id = next((item.project_id for item in lineage or [] if item.project_id), None)
        source = self.source(connection, cache)
        if project_id is None or source is None or source.unresolved or len(source.sessions) != 1:
            return False
        source_session_id, source_project = source.sessions[0]
        project = factory.project(project_id)
        if source_project != project_id or project is None or not factory.project_active(project):
            return False
        session = self._conversations.get_conversation(
            source_session_id,
            label_keys=(
                *SESSION_SCOPE_LABEL_KEYS,
                FORWARDED_INPUT_CAP_LABEL,
                PROJECT_IDENTITY_LABEL_KEY,
            ),
        )
        if session is None:
            return False
        if session.labels.get(PROJECT_IDENTITY_LABEL_KEY):
            level_cap = automation_level_cap(session)
        else:
            forwarded = forwarded_caps_enabled(connection.app, project.user_id)
            level_cap = effective_level_cap(session.labels, forwarded=forwarded)
        try:
            caller = agent_caller(
                factory,
                project,
                source_session_id,
                self._owner(connection),
                level_cap,
                conversation=session,
            )
        except OmnigentError:
            return False
        return caller.level >= LEVEL_MANAGE

    def hidden_ids(
        self,
        connection: HTTPConnection,
        conversations: list[Any],
        *,
        fresh_identity: bool = False,
    ) -> set[str]:
        if not agent_scope_enabled(connection):
            return set()
        if fresh_identity:
            connection = self._fresh_account_connection(connection)
        cache: dict[str, Any] = {}
        source = self.source(connection, cache)
        if source is None:
            return set()
        hidden = [
            conv
            for conv in conversations
            if not self._own_target(connection, conv, cache) and self.hidden(conv, source, cache)
        ]
        return {conv.id for conv in hidden} - self._ordinary_peers(
            connection, source, hidden, cache
        )

    def project_for_create(
        self,
        connection: HTTPConnection,
        parent_id: str | None,
        project_id: str | None,
        explicit_project: bool,
    ) -> str | None:
        """Resolve the creation project without allowing an agent to change its scope."""
        if not agent_scope_enabled(connection):
            return project_id
        cache: dict[str, Any] = connection.scope.get(_FORK_ANCESTRY_KEY, {})
        if parent_id:
            self.require(connection, parent_id, "change", cache=cache)
            parent = self._get(parent_id, cache)
            lineage = self._lineage(parent, cache) if parent else None
            if lineage is None:
                raise OmnigentError(
                    "The parent's project could not be checked", code=ErrorCode.FORBIDDEN
                )
            selected = next((item.project_id for item in lineage if item.project_id), None)
            # Only a project other than the parent's needs the caller's origins, unfiled or not.
            if explicit_project and (project_id or None) != selected:
                source = self.source(connection, cache, include_unfiled=True)
                if source is not None and self.ordinary_scope(
                    connection, source, selected, project_id
                ):
                    return project_id
        else:
            from omnigent.server.factory_turn_cap import enabled

            if ORCHESTRATION_SOURCE_HEADER in connection.headers and enabled(
                connection.app, self._owner(connection)
            ):
                # Only /fork seeds the scope cache, so creation starts empty; reused rows
                # must carry cap labels, except the source supplied by ownership.
                connection.state._creation_cap_ancestry = cache
            source = self.source(connection, cache)
            if source is None:
                return project_id
            projects = {project for _, project in source.sessions if project is not None}
            if (explicit_project or len(projects) != 1) and self.ordinary_scope(
                connection, source, project_id
            ):
                return project_id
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
            operation: SessionOperation = "change"
            if event_type in _RUNNER_SESSION_EVENT_TYPES or event_type == "external_btw_dismiss":
                operation = "own"
            elif event_type == "session_message":
                operation = "peer_message"
            checks: list[tuple[str, SessionOperation]] = [(session_id, operation)]
            # A superseded report only redirects readers; it never changes its target.
            if event_type == "external_session_superseded":
                target = event.data.get("target_conversation_id")
                if isinstance(target, str):
                    checks.append((target, "read"))
            for target, operation in checks:
                if (target, operation) not in checked:
                    self.require(connection, target, operation)
                    checked.add((target, operation))

    def _require_patch_scope(
        self, connection: HTTPConnection, session_id: str, body: dict[str, Any]
    ) -> None:
        """Check a patch that moves or rebinds a session, off the event loop."""
        cache: dict[str, Any] = {}
        # One change check covers the whole patch, on the rows the placement rule reads.
        self.require(connection, session_id, "change", cache=cache)
        target = self._get(session_id, cache)
        if target is not None and _TURN_LEVEL_CAP_LABEL in target.labels:
            # A capped replacement can confirm the inherited runner without rebinding it.
            if (
                set(body) == {"runner_id"}
                and body["runner_id"] == target.runner_id
                and self._own_target(connection, target, cache)
            ):
                connection.scope["agent_runner_confirmation"] = (session_id, target.runner_id)
                return
        elif target is not None:
            source = self.source(connection, cache, include_unfiled=True)
            lineage = self._lineage(target, cache)
            nest_source_id = body.get("nest_source_id")
            nest_source = (
                self._get(nest_source_id, cache) if isinstance(nest_source_id, str) else None
            )
            if nest_source_id and nest_source is None:
                nest_lineage = None
            else:
                nest_lineage = self._lineage(nest_source, cache) if nest_source is not None else []
            if source is not None and lineage is not None and nest_lineage is not None:
                filed = next((item.project_id for item in lineage if item.project_id), None)
                nest_project = next(
                    (item.project_id for item in nest_lineage if item.project_id), None
                )
                destination = body.get("project_id")
                if (destination is None or isinstance(destination, str)) and self.ordinary_scope(
                    connection, source, filed, nest_project, destination or None
                ):
                    return
        raise OmnigentError("Agents cannot move or rebind sessions", code=ErrorCode.FORBIDDEN)

    def dependency(self) -> Callable[[HTTPConnection], Awaitable[None]]:
        async def refuse_other_project_session(connection: HTTPConnection) -> None:
            if not agent_scope_enabled(connection):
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
                    await asyncio.to_thread(
                        self._require_patch_scope, connection, session_id, body
                    )
                    return  # The placement check already ran the change check.
            if method == "POST" and path.endswith("/events"):
                return  # Parsed events are authorized together by the handler.
            operation: SessionOperation = "read" if method in {"GET", "HEAD"} else "change"
            if method == "POST" and path.endswith("/fork"):
                operation = "fork"
            elif method == "POST" and path.endswith(
                (
                    "/mcp",
                    f"/mcp{PI_ASK_MCP_PATH_SUFFIX}",
                    "/policies/evaluate",
                    "/hooks/route-turn",
                    "/recovery/admit",
                )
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
    connection: Any,
    session_id: str,
    operation: SessionOperation = "change",
    *,
    fresh_source: bool = False,
    cache: dict[str, Any] | None = None,
) -> None:
    """Apply the same policy to session IDs that are not in a route's path."""
    if agent_scope_enabled(connection):
        connection = _scope_connection(connection)
        await asyncio.to_thread(
            connection.app.state.agent_session_scope.require,
            connection,
            session_id,
            operation,
            fresh_source=fresh_source,
            cache=cache,
        )


async def require_automation_scope(
    connection: HTTPConnection,
    session_id: str | None,
    project_id: str | None = None,
    *,
    rrule: str | None = None,
    **target_context: Any,
) -> bool:
    """Check a scheduled target, including tasks that would create a new session."""
    if agent_scope_enabled(connection):
        return await asyncio.to_thread(
            connection.app.state.agent_session_scope.require_automation,
            connection,
            session_id,
            project_id,
            rrule=rrule,
            **target_context,
        )
    return False


async def scope_session_create(connection: HTTPConnection, body: Any) -> None:
    """Apply the creation rule to either JSON or multipart metadata."""
    if agent_scope_enabled(connection):
        explicit_project = "project_id" in body.model_fields_set
        body.project_id = await asyncio.to_thread(
            connection.app.state.agent_session_scope.project_for_create,
            connection,
            body.parent_session_id or body.sibling_source_id,
            body.project_id,
            explicit_project,
        )
        if not explicit_project:
            # Execution children follow their parent's filing when it changes.
            if body.parent_session_id:
                # Keep the resolved scope for launch defaults without filing the child.
                connection.state.child_project_id = body.project_id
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


async def require_session_events(
    connection: Any,
    session_id: str,
    events: Sequence[Any],
    *,
    ancestry: dict[str, Conversation | None] | None = None,
) -> None:
    """Check parsed events, optionally reusing rows loaded with SESSION_SCOPE_LABEL_KEYS."""
    if agent_scope_enabled(connection):
        connection = _scope_connection(connection)
        if ancestry is not None:
            # Keep these rows local to this check, even when a retry uses the same request.
            connection = HTTPConnection({**connection.scope, _EVENT_ANCESTRY_KEY: ancestry})
        await asyncio.to_thread(
            connection.app.state.agent_session_scope.require_events, connection, session_id, events
        )
