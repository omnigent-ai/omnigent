"""The Factory's runtime for one server: its gates and its lazily created stores.

Core reaches Factory only through the :class:`FactoryRuntime` on
``app.state.factory``, and only after asking it whether Factory is on. Until then
it creates no store, opens no connection and runs no query, so with the
``factory`` flag off the server behaves as if Factory weren't there.

A project is a Factory project when Factory is on for its owner and the project
has turned it on (``projects.config.factory.enabled``).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard, TypeVar

from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker, now_epoch
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.agent_rules import find_agent, require_agent_keeps_approval
from omnigent.factory.identity_store import (
    SqlAlchemyProjectIdentityStore,
    api_identity_id,
    parse_id,
    retired_identities,
)
from omnigent.factory.project_settings import (
    SqlAlchemyFactorySettingsStore,
    factory_settings,
    factory_turned_on,
)
from omnigent.factory.role_launch import role_requires_approval
from omnigent.factory.session_overlay import identity_create_fields, with_project_defaults
from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
from omnigent.server.auth import RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC
from omnigent.server.session_hooks import register_session_hooks
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.project_store import FACTORY_CONFIG_KEY, ProjectStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    MAX_LEVELS_BATCH,
    ProjectAccessProvider,
)
from omnigent.stores.project_store.sqlalchemy_store import project_entity
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
    from omnigent.factory.identity_store import ProjectIdentity
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores import AgentStore
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)
_ROLE_LINEAGE_MAX = 32

#: Most ticket batches one project delete removes, so a delete request stays bounded.
PROJECT_DELETE_MAX_BATCHES = 50
#: Seconds between beta retention runs (the expiry purge, then the deleted-project sweep).
BETA_RETENTION_INTERVAL_SECONDS = 600.0
#: Most project ids one ``shared_with_me`` call asks for.
SHARED_PROJECT_PAGE = 100
#: Most ``shared_with_me`` calls one page makes; the rest is left to the next page.
SHARED_PROJECT_CALLS = 3
_SESSION_LEVELS = frozenset({LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE})


_EventT = TypeVar("_EventT")


class IdentitySessionLive(OmnigentError):
    """The identity already has a live session; session create doesn't replace it.

    :param name: The identity's name.
    :param session_id: That session's id.
    """

    def __init__(self, name: str, session_id: str) -> None:
        super().__init__(
            f"{name} is already working in session {session_id}; send it a message instead",
            code=ErrorCode.CONFLICT,
        )
        self.session_id = session_id


@dataclass(frozen=True)
class IdentityStart:
    """What starting a session as an identity needs.

    :param identity_id: The identity's stored id.
    :param fields: The create fields its overrides set.
    :param active_session_id: Its active session when this was read, so binding the
        new session can check that no other start bound one meanwhile.
    """

    identity_id: str
    fields: dict[str, Any]
    active_session_id: str | None


@dataclass(frozen=True)
class SessionCostDelta:
    """A priced turn's cost in a Factory session."""

    conversation: Conversation
    owner_id: str | None
    delta_usd: float


@dataclass(frozen=True)
class SessionTurnEnd:
    """A turn's end in a Factory session; ``status`` is ``completed``, ``failed``, ..."""

    conversation: Conversation
    owner_id: str | None
    status: str


class FactoryToolProvider(Protocol):
    """Factory tools, served to Factory sessions as the ``_omnigent_factory`` MCP service."""

    def tools(self) -> list[dict[str, Any]]:
        """Its tools in MCP ``tools/list`` shape (``name``, ``description``, ``inputSchema``)."""
        ...

    async def call(
        self,
        conversation: Conversation,
        name: str,
        arguments: dict[str, Any],
        actor: dict[str, str] | None,
    ) -> dict[str, Any]:
        """Run one of its tools for *actor*, the caller policies see (``{"run_as": ...}``).

        Returns ``{"result": {"output": str}, "isError": bool}``.
        """
        ...


class _ProjectReader:
    """Reads a project by id in the current workspace, whoever owns it."""

    def __init__(self, storage_location: str) -> None:
        self._session = make_named_managed_session_maker(
            get_or_create_engine(storage_location), query_name_prefix="omnigent.factory.runtime"
        )

    def get(self, project_id: str) -> Project | None:
        parsed = parse_id(project_id)
        if parsed is None:
            return None
        with self._session("select_factory_project") as session:
            row = session.get(SqlProject, (current_workspace_id(), parsed))
            return project_entity(row) if row is not None else None


def _beta_closed(_project_id: str) -> bool:
    """Beta reads and writes stay off until their hooks land; retention isn't gated."""
    return False


IDENTITY_START_TIMEOUT_SECONDS = 300


class FactoryRuntime:
    """Factory's gates and stores for one server.

    :param storage_location: The database URI the Factory tables live in.
    :param enabled_for: Resolve the ``factory`` flag for the supplied owner, independently
        of the current request identity.
    :param may_be_enabled: Optional query-free check for a globally disabled flag.
        Without it, an unknown project owner must be resolved before checking the flag.
    :param access_provider: The server's project access provider.
    :param conversation_store: Reads a session for its turn-end hooks.
    :param session_owner: The user a session's gates are checked for.
    :param project_store: Reads the projects a caller's access depends on; without
        one, nothing is shared.
    :param agent_store: Reads the agents identities run; without one, identity
        sessions can't start.
    :param agent_cache: Reads those agents' specs.
    """

    def __init__(
        self,
        storage_location: str,
        *,
        enabled_for: Callable[[str | None], bool],
        access_provider: ProjectAccessProvider,
        may_be_enabled: Callable[[], bool] | None = None,
        conversation_store: ConversationStore | None = None,
        session_owner: Callable[[Conversation], str | None] | None = None,
        project_store: ProjectStore | None = None,
        agent_store: AgentStore | None = None,
        agent_cache: AgentCache | None = None,
    ) -> None:
        self._storage_location = storage_location
        self.agent_store = agent_store
        self.agent_cache = agent_cache
        self._enabled_for = enabled_for
        self._may_be_enabled = may_be_enabled
        self._access_provider = access_provider
        self._sessions = conversation_store
        self._session_owner = session_owner
        self._project_store = project_store
        self._lock = threading.Lock()
        self._stores: dict[str, Any] = {}
        self._tool_providers: list[FactoryToolProvider] = []
        self._cost_callbacks: list[Callable[[SessionCostDelta], None]] = []
        self._turn_callbacks: list[Callable[[SessionTurnEnd], None]] = []
        self._unregister_hooks: Callable[[], None] | None = None

    def enabled_for(self, owner_id: str | None) -> bool:
        """Whether the ``factory`` flag is on for *owner_id*. Runs no query."""
        return self._enabled_for(owner_id)

    def may_be_enabled(self) -> bool:
        """Whether an unknown project owner could have Factory enabled. Runs no query."""
        return self._may_be_enabled is None or self._may_be_enabled()

    def project_active(self, project: Project) -> bool:
        """Whether Factory is enabled for the owner and project, with a Lead witness."""
        return (
            self._enabled_for(project.user_id)
            and factory_settings(project.config).get("enabled") is True
            and factory_turned_on(self.settings.snapshot(project))
        )

    def session_active(self, conversation: Conversation, owner_id: str | None) -> bool:
        """Whether *conversation* is a Factory session: Factory is on for its owner
        *owner_id* (``None`` on a single-user server), and its project is a Factory project.

        Runs no query unless the session is in a project and the flag is on for its
        owner; then it reads the project by primary key.
        """
        if conversation.project_id is None or not self._enabled_for(owner_id):
            return False
        project = self.project(conversation.project_id)
        return project is not None and self.project_active(project)

    # ── Tools ───────────────────────────────────────────────────────────────

    def register_tool_provider(self, provider: FactoryToolProvider) -> Callable[[], None]:
        """Serve *provider*'s tools to Factory sessions; returns a function that stops it."""
        self._tool_providers.append(provider)

        def unregister() -> None:
            if provider in self._tool_providers:
                self._tool_providers.remove(provider)

        return unregister

    def has_tool_providers(self) -> bool:
        """Whether any tools are registered; when not, sessions are offered none. No query."""
        return bool(self._tool_providers)

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [tool for provider in tuple(self._tool_providers) for tool in provider.tools()]

    async def call_tool(
        self,
        conversation: Conversation,
        name: str,
        arguments: dict[str, Any],
        actor: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        for provider in tuple(self._tool_providers):
            if any(tool.get("name") == name for tool in provider.tools()):
                return await provider.call(conversation, name, arguments, actor)
        return {"result": {"output": f"Unknown Factory tool {name!r}"}, "isError": True}

    # ── Session hooks ───────────────────────────────────────────────────────

    def on_cost_delta(
        self, callback: Callable[[SessionCostDelta], None], *, enabled: Callable[[], bool]
    ) -> Callable[[], None]:
        """Call *callback*, off the request path, for each priced turn in a Factory session.

        Registers nothing unless *enabled*, Factory's deployment-wide flag, is on; it's
        read without a user scope, as beta retention's is. Events can be dropped, and
        turn ends can repeat, so callbacks must be idempotent.
        """
        return self._add_hook(self._cost_callbacks, callback, enabled)

    def on_turn_end(
        self, callback: Callable[[SessionTurnEnd], None], *, enabled: Callable[[], bool]
    ) -> Callable[[], None]:
        """Call *callback*, off the request path, when a turn in a Factory session ends.

        Registers nothing unless *enabled*, Factory's deployment-wide flag, is on; it's
        read without a user scope, as beta retention's is. Each turn end rechecks the
        global gate before loading the session and its owner. Turn ends can repeat,
        so callbacks must be idempotent.
        """
        return self._add_hook(self._turn_callbacks, callback, enabled)

    def _add_hook(
        self,
        callbacks: list[Callable[[_EventT], None]],
        callback: Callable[[_EventT], None],
        enabled: Callable[[], bool],
    ) -> Callable[[], None]:
        if not contextvars.Context().run(enabled):
            return lambda: None
        # The first callback joins the server's session hooks; until then they stay idle.
        with self._lock:
            callbacks.append(callback)
            if self._unregister_hooks is None:
                self._unregister_hooks = register_session_hooks(self)

        def remove() -> None:
            with self._lock:
                if callback in callbacks:
                    callbacks.remove(callback)

        return remove

    def cost_delta(
        self, conversation: Conversation, owner_id: str | None, delta_usd: float
    ) -> None:
        """:class:`~omnigent.server.session_hooks.SessionHooks`: runs on the hook worker."""
        if self._cost_callbacks and self.session_active(conversation, owner_id):
            self._run_hooks(
                self._cost_callbacks, SessionCostDelta(conversation, owner_id, delta_usd)
            )

    def turn_end(self, session_id: str, status: str) -> None:
        """:class:`~omnigent.server.session_hooks.SessionHooks`: runs on the hook worker."""
        if (
            not self._turn_callbacks
            or self._sessions is None
            or self._session_owner is None
            or not self.may_be_enabled()
        ):
            return
        conversation = self._sessions.get_conversation(session_id)
        if conversation is None:
            return
        owner_id = self._session_owner(conversation)
        if self.session_active(conversation, owner_id):
            self._run_hooks(self._turn_callbacks, SessionTurnEnd(conversation, owner_id, status))

    @staticmethod
    def _run_hooks(callbacks: list[Callable[[_EventT], None]], event: _EventT) -> None:
        for callback in tuple(callbacks):
            try:
                callback(event)
            except Exception:
                _logger.exception("A Factory session hook failed")

    def live_identity_session(
        self, project: Project, identity: ProjectIdentity
    ) -> Conversation | None:
        """The identity's active session while it still works as the identity: not
        deleted, archived or closed, and still in the project under its label."""
        if identity.active_session_id is None or self._sessions is None:
            return None
        session = self._sessions.get_conversation(identity.active_session_id)
        if session is None:
            return None
        pending = session.labels.get(PROJECT_IDENTITY_PENDING_LABEL_KEY)
        if (
            session.archived
            or is_session_closed(session.labels, session.title)
            or session.project_id != project.id
            or (session.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY) != identity.id
        ):
            if pending == "1" and not self._sessions.replace_label_if(
                session.id, PROJECT_IDENTITY_PENDING_LABEL_KEY, expected="1", value="abandoned"
            ):
                raise OmnigentError(
                    "The identity start changed; retry using its current session",
                    code=ErrorCode.CONFLICT,
                )
            return None
        if pending == "abandoned" or (
            pending == "1" and now_epoch() - session.created_at >= IDENTITY_START_TIMEOUT_SECONDS
        ):
            if pending == "abandoned" or self._sessions.replace_label_if(
                session.id, PROJECT_IDENTITY_PENDING_LABEL_KEY, expected="1", value="abandoned"
            ):
                self._sessions.update_conversation(session.id, archived=True)
                return None
        return session

    def finish_identity_session_start(self, session_id: str) -> None:
        """Commit readiness only while this creator still owns its reservation."""
        if self._sessions is None or not self._sessions.replace_label_if(
            session_id, PROJECT_IDENTITY_PENDING_LABEL_KEY, expected="1", value=None
        ):
            raise OmnigentError(
                "The identity start expired; retry using its current session",
                code=ErrorCode.CONFLICT,
            )

    async def wait_identity_session_ready(self, session_id: str) -> Conversation:
        """Wait for a cross-replica reservation to leave rollback-sensitive creation."""
        deadline = asyncio.get_running_loop().time() + 10
        while self._sessions is not None:
            session = await asyncio.to_thread(self._sessions.get_conversation, session_id)
            if session is None or session.archived:
                break
            if PROJECT_IDENTITY_PENDING_LABEL_KEY not in session.labels:
                return session
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.05)
        raise OmnigentError(
            "The identity session has not finished starting; retry the request",
            code=ErrorCode.CONFLICT,
        )

    def require_coordination(self, source_session_id: str | None, action: str) -> None:
        """Keep role side chats and their descendants limited to reads and comments.

        Unreadable creator provenance denies coordination, including after deletion.
        """
        if source_session_id is None:
            return
        if self._sessions is None:
            raise OmnigentError("Session ancestry is unavailable", code=ErrorCode.FORBIDDEN)
        sessions: dict[str, Conversation | None] = {}
        visiting: set[str] = set()
        checked: set[str] = set()

        def unavailable() -> OmnigentError:
            return OmnigentError(
                f"{action} isn't open while its session ancestry cannot be checked",
                code=ErrorCode.FORBIDDEN,
            )

        def load(session_id: str) -> Conversation | None:
            if session_id not in sessions:
                if len(sessions) >= _ROLE_LINEAGE_MAX:
                    raise unavailable()
                assert self._sessions is not None
                sessions[session_id] = self._sessions.get_conversation(session_id)
            return sessions[session_id]

        def visit(current: Conversation) -> None:
            if current.id in visiting:
                raise unavailable()
            if current.id in checked:
                return
            visiting.add(current.id)
            side_sources = dict.fromkeys(
                (current.side_chat_parent_id, current.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY))
            )
            for source_id in side_sources:
                if not source_id:
                    continue
                source = load(source_id)
                if role_requires_approval(current.labels) or (
                    source is not None and role_requires_approval(source.labels)
                ):
                    raise OmnigentError(
                        f"{action} is for the role's own session, {source_id}; "
                        "a side chat of it can read and comment. Ask that session instead",
                        code=ErrorCode.FORBIDDEN,
                    )
                if source is not None:
                    visit(source)
            creator_id = current.labels.get(CREATED_BY_SESSION_LABEL_KEY)
            if creator_id:
                creator = load(creator_id)
                if (
                    creator is None
                    or self._session_owner is None
                    or self._session_owner(creator) != self._session_owner(current)
                ):
                    raise unavailable()
                # Provenance only restricts coordination; it never grants project access.
                visit(creator)
            if current.parent_conversation_id:
                parent = load(current.parent_conversation_id)
                if parent is not None:
                    visit(parent)
            visiting.remove(current.id)
            checked.add(current.id)

        source = load(source_session_id)
        if source is not None:
            visit(source)

    def check_identity_start(
        self,
        project: Project,
        identity: ProjectIdentity,
        *,
        source_session_id: str | None,
        from_agent: bool,
    ) -> None:
        """Refuse a start the caller may not make. The caller is the project's owner:
        in person, any identity that isn't retired; as a verified agent session in the
        project, any of those but the Lead, and only through the identity's start route.

        :param source_session_id: The verified agent session the start route passes
            for the agent that called it.
        :param from_agent: Whether a runner sent the request, verified or not.
        :raises OmnigentError: ``INVALID_INPUT`` for a retired identity; ``FORBIDDEN``
            otherwise.
        """
        if identity.id in retired_identities(factory_settings(project.config)):
            raise OmnigentError(
                f"{identity.name} is retired; restore it to start its sessions",
                code=ErrorCode.INVALID_INPUT,
            )
        if source_session_id is None:
            if from_agent:
                # Session create places an agent's session on the agent's own host,
                # while the route keeps the identity's placement.
                route = f"/v1/projects/{project.id}/identities/{api_identity_id(identity.id)}"
                raise OmnigentError(
                    f"An agent starts {identity.name}'s session from its own session, "
                    f"with POST {route}/session",
                    code=ErrorCode.FORBIDDEN,
                )
            return
        if identity.is_lead:
            raise OmnigentError(
                "Only the project owner, in person, can start the Lead's session",
                code=ErrorCode.FORBIDDEN,
            )
        source = self._sessions.get_conversation(source_session_id) if self._sessions else None
        if source is None or source.project_id != project.id:
            raise OmnigentError(
                "Only an agent working in this project can start its identities' sessions",
                code=ErrorCode.FORBIDDEN,
            )

    def identity_session_fields(
        self,
        project: Project,
        identity_id: str,
        *,
        explicit: Collection[str],
        source_session_id: str | None = None,
        from_agent: bool = False,
        managed: bool = False,
    ) -> IdentityStart:
        """The identity to start a session as in *project*, and the create fields it sets.

        The caller has already loaded *project* as its owner. Nobody starts an identity
        that has a live session, and an agent starts one only through the identity's
        start route, which sets nothing but the identity. The session's agent, the
        identity's or else the project's, must keep approval.

        :param explicit: The create fields the request sets; the identity's overrides
            apply to the rest.
        :param source_session_id: The verified agent session the start route passes
            for the agent that called it.
        :param from_agent: Whether a runner sent the request, verified or not.
        :param managed: Whether the session gets a new managed host rather than a
            connected one, so it takes none of the project's placement.
        :raises OmnigentError: ``INVALID_INPUT`` when the project hasn't turned Factory
            on, the identity is retired, the overrides can't apply, or the agent opts
            into skipping approval or can't be read; ``FORBIDDEN`` for a start the
            caller may not make; :class:`IdentitySessionLive` (``CONFLICT``) when the
            identity is already working; ``NOT_FOUND`` without the identity.
        """
        if not self.project_active(project):
            raise OmnigentError(
                "This project hasn't turned Factory on", code=ErrorCode.INVALID_INPUT
            )
        identity = self.identities.get_identity(project.id, identity_id)
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        self.check_identity_start(
            project, identity, source_session_id=source_session_id, from_agent=from_agent
        )
        # Whoever asks, the owner in person too: session create never replaces a live one.
        if (live := self.live_identity_session(project, identity)) is not None:
            raise IdentitySessionLive(identity.name, live.id)
        if self.agent_store is None:
            raise OmnigentError(
                "This server can't check the agents identities run", code=ErrorCode.INVALID_INPUT
            )
        fields = identity_create_fields(
            with_project_defaults(identity.session_overrides, project.config, managed=managed),
            explicit=explicit,
        )
        agent_id = fields.get("agent_id")
        if agent_id is None and "agent_id" not in explicit:
            agent_id = project.config.get("agent_id")
        agent = find_agent(self, agent_id) if isinstance(agent_id, str) else None
        if agent is not None:
            require_agent_keeps_approval(self, agent, identity.name)
        return IdentityStart(identity.id, fields, identity.active_session_id)

    def _sharing_on_for(self, user_id: str | None) -> TypeGuard[str]:
        """Whether *user_id* may get access through others' projects. Runs no query."""
        if not user_id or user_id in (RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC):
            return False
        return self._project_store is not None and self.may_be_enabled()

    def _active_projects(self, project_ids: Iterable[str | None]) -> dict[str, Project]:
        """The Factory projects among *project_ids*, read in bounded batches."""
        assert self._project_store is not None
        projects: dict[str, Project] = {}
        wanted = dict.fromkeys(parsed for value in project_ids if (parsed := parse_id(value)))
        for chunk in batched(wanted, MAX_LEVELS_BATCH):
            projects.update(self._project_store.get_for_access(chunk))
        return {key: project for key, project in projects.items() if self.project_active(project)}

    def _session_projects(
        self, user_id: str | None, sessions: Sequence[Conversation]
    ) -> dict[str, Project]:
        """The active Factory project each top-level session in *sessions* is filed in."""
        if not self._sharing_on_for(user_id):
            return {}
        filed = {
            session.id: session.project_id or ""
            for session in sessions
            if session.parent_conversation_id is None
        }
        projects = self._active_projects(filed.values()) if any(filed.values()) else {}
        return {
            session_id: projects[project_id]
            for session_id, project_id in filed.items()
            if project_id in projects
        }

    def session_levels(
        self, user_id: str | None, sessions: Sequence[Conversation]
    ) -> dict[str, int]:
        """The session level *user_id* holds on each of *sessions* through its Factory project.

        Only top-level sessions in active projects are asked about, at most
        ``MAX_LEVELS_BATCH`` per provider call. Levels other than READ, EDIT and
        MANAGE are dropped.
        """
        asked = list(self._session_projects(user_id, sessions))
        if not asked or user_id is None:
            return {}
        levels: dict[str, int] = {}
        for chunk in batched(asked, MAX_LEVELS_BATCH):
            answer = self._access_provider.session_levels(user_id, chunk)
            levels.update(
                (session_id, answer[session_id])
                for session_id in chunk
                if answer.get(session_id) in _SESSION_LEVELS
            )
        return levels

    def shares_input(self, user_id: str, session: Conversation) -> bool:
        """Whether *session*'s Factory project lets anyone but *user_id* add input to it."""
        project = self._session_projects(user_id, [session]).get(session.id)
        if project is None:
            return False
        if project.user_id != user_id:
            return True
        page = self._access_provider.grants(project, after=None, limit=MAX_LEVELS_BATCH)
        # An incomplete grant set cannot establish private ownership within our work budget.
        return page.next_cursor is not None or any(
            grant.user_id != user_id and grant.level in (LEVEL_EDIT, LEVEL_MANAGE)
            for grant in page.items
        )

    def project_level(self, project: Project, user_id: str | None) -> int | None:
        """*user_id*'s level on *project*: MANAGE for its owner, else what its shares give.

        The provider is asked only for a user sharing applies to (see
        :meth:`shared_projects`); everyone else gets ``None``.
        """
        if project.user_id == user_id:
            return LEVEL_MANAGE
        if not self._sharing_on_for(user_id):
            return None
        level = self._access_provider.level(project, user_id)
        return level if level in GRANTABLE_LEVELS else None

    def shared_projects(
        self, user_id: str | None, project_ids: Sequence[str] | None = None
    ) -> list[tuple[Project, int]]:
        """Others' Factory projects shared with *user_id*, with its level on each.

        Looks among *project_ids*, or else among the first page
        :meth:`shared_projects_page` returns. A named project is read, and must be
        active, before the provider is asked about it.
        """
        if project_ids is None:
            return self.shared_projects_page(user_id)[0]
        if not self._sharing_on_for(user_id):
            return []
        return self._with_levels(user_id, project_ids)

    def shared_projects_page(
        self, user_id: str | None, *, after: str | None = None, limit: int = MAX_LEVELS_BATCH
    ) -> tuple[list[tuple[Project, int]], str | None]:
        """One page of the Factory projects shared with *user_id*, and the next page's cursor.

        Reads up to *limit* (at most ``MAX_LEVELS_BATCH``) of the ids the provider lists
        after *after*, in at most :data:`SHARED_PROJECT_CALLS` provider calls. Projects
        that are off, or that the caller owns, are left out, so a page can hold fewer,
        even none, and still have a next page.

        :raises OmnigentError: ``INVALID_INPUT`` when the provider refuses *after*.
        """
        if not self._sharing_on_for(user_id):
            return [], None
        limit = max(1, min(limit, MAX_LEVELS_BATCH))
        listed: list[str] = []
        cursor = after
        for call in range(SHARED_PROJECT_CALLS):
            try:
                page = self._access_provider.shared_with_me(
                    user_id, after=cursor, limit=min(SHARED_PROJECT_PAGE, limit - len(listed))
                )
            except ValueError as exc:
                # Only the caller's cursor can be malformed; the provider's own are not.
                if call or after is None:
                    raise
                raise OmnigentError("Invalid cursor", code=ErrorCode.INVALID_INPUT) from exc
            listed += page.items
            cursor = page.next_cursor
            if cursor is None or len(listed) >= limit:
                break
        return self._with_levels(user_id, listed), cursor

    def _with_levels(self, user_id: str, project_ids: Sequence[str]) -> list[tuple[Project, int]]:
        projects = [
            project
            for project in self._active_projects(project_ids).values()
            if project.user_id != user_id
        ]
        if not projects:
            return []
        levels = self._access_provider.levels([project.id for project in projects], user_id)
        return [
            (project, levels[project.id])
            for project in projects
            if levels.get(project.id) in GRANTABLE_LEVELS
        ]

    def _store(self, name: str, build: Callable[[], Any]) -> Any:
        store = self._stores.get(name)
        if store is None:
            with self._lock:
                store = self._stores.get(name)
                if store is None:
                    store = self._stores[name] = build()
        return store

    def project(self, project_id: str) -> Project | None:
        """The project with *project_id* in the current workspace, whoever owns it.

        For server-side hooks that start from a session rather than an owner. Runs one
        primary-key query.
        """
        reader = self._store("projects", lambda: _ProjectReader(self._storage_location))
        return reader.get(project_id)

    @property
    def settings(self) -> SqlAlchemyFactorySettingsStore:
        return self._store(
            "settings", lambda: SqlAlchemyFactorySettingsStore(self._storage_location)
        )

    @property
    def tickets(self) -> SqlAlchemyProjectTicketStore:
        return self._store("tickets", lambda: SqlAlchemyProjectTicketStore(self._storage_location))

    @property
    def identities(self) -> SqlAlchemyProjectIdentityStore:
        return self._store(
            "identities", lambda: SqlAlchemyProjectIdentityStore(self._storage_location)
        )

    @property
    def beta(self) -> SqlAlchemyBetaFactoryStore:
        """The beta store, on its own small pool, opened on first use."""

        def build() -> SqlAlchemyBetaFactoryStore:
            from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

            return SqlAlchemyBetaFactoryStore(self._storage_location, gate=_beta_closed)

        return self._store("beta", build)

    def delete_project_data(self, project: Project) -> bool:
        """Remove *project*'s Factory data before the project row is deleted.

        It runs for any project with a Factory namespace, even after the feature
        or project opt-in is turned off, so deletion leaves no core rows behind.
        Beta rows are removed by the deleted-project
        sweep, so beta latency and failures never enter this request.

        :returns: ``False`` when tickets remain after this call's batches, so the
            caller must keep the project row and try again; otherwise ``True``.
        """
        if FACTORY_CONFIG_KEY not in project.config:
            return True
        for _ in range(PROJECT_DELETE_MAX_BATCHES):
            if not self.tickets.delete_project_tickets(project.id).has_more:
                break
        else:
            if self.tickets.list_tickets(project.id, limit=1).items:
                return False
        self.identities.delete_project_identities(project.id)
        self._access_provider.on_project_deleted(project)
        return True

    def start_beta_retention(self, *, enabled: Callable[[], bool]) -> asyncio.Task[None] | None:
        """Start retention while the deployment's user-independent background gate is open."""
        if not enabled():
            return None
        return asyncio.create_task(self.run_beta_retention(enabled=enabled))

    async def run_beta_retention(
        self,
        *,
        enabled: Callable[[], bool],
        interval_seconds: float = BETA_RETENTION_INTERVAL_SECONDS,
    ) -> None:
        """Every *interval_seconds*, run the beta purge and then the deleted-project sweep.

        Start it only while the background gate is open; *enabled* is asked again
        before each run, so turning the flag off stops the work at the next run.
        Every process may run it: the workers' leases let one run at a time. When
        cancelled mid-run, it lets that bounded run finish and release its lease.
        """
        holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        while True:
            await asyncio.sleep(interval_seconds)
            if not enabled():
                continue
            run = asyncio.ensure_future(asyncio.to_thread(self._retention_run, holder))
            try:
                await asyncio.shield(run)
            except asyncio.CancelledError:
                await asyncio.wait([run])
                raise

    def _retention_run(self, holder: str) -> None:
        from omnigent.factory.beta.workers import run_purge, run_sweep

        try:
            run_purge(self.beta, holder=holder)
            run_sweep(self.beta, holder=holder)
        except Exception:
            _logger.exception("Factory beta retention run failed")

    def close(self) -> None:
        """Leave the server's session hooks and release the beta store's pool, if opened."""
        with self._lock:
            unregister, self._unregister_hooks = self._unregister_hooks, None
        if unregister is not None:
            unregister()
        beta = self._stores.get("beta")
        if beta is not None:
            beta.close()
