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
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard, TypeVar

from omnigent.db.account_authority import (
    account_authority_scope,
    account_generation,
    current_account_user,
)
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore, parse_id
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_turned_on
from omnigent.factory.session_overlay import identity_create_fields
from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
from omnigent.server.auth import RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC
from omnigent.server.session_hooks import register_session_hooks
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

if TYPE_CHECKING:
    from fastapi import FastAPI

    from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
    from omnigent.server.auth import AuthProvider
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

#: Most ticket batches one project delete removes, so a delete request stays bounded.
PROJECT_DELETE_MAX_BATCHES = 50
#: Seconds between beta retention runs (the expiry purge, then the deleted-project sweep).
BETA_RETENTION_INTERVAL_SECONDS = 600.0
#: Most project ids one ``shared_with_me`` call asks for.
SHARED_PROJECT_PAGE = 100
#: Most ``shared_with_me`` calls one page makes; the rest is left to the next page.
SHARED_PROJECT_CALLS = 3
_SESSION_LEVELS = frozenset({LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE})
#: How long the beta gate trusts a project's opt-in and owner before reading them again.
BETA_GATE_TTL_SECONDS = 5.0
#: Most projects the beta gate remembers on a pod; the least recently used go first.
BETA_GATE_CACHE_MAX = 10_000


_EventT = TypeVar("_EventT")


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
    """Factory tools, served to Factory sessions as the ``omnigent_factory`` MCP service."""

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


class FactoryRuntime:
    """Factory's gates and stores for one server.

    :param storage_location: The database URI the Factory tables live in.
    :param enabled_for: Whether the ``factory`` flag is on for an owner; call it as
        that user (in their request, or in their identity scope for background work).
    :param access_provider: The server's project access provider.
    :param conversation_store: Reads a session for its turn-end hooks.
    :param session_owner: The user a session's gates are checked for.
    :param project_store: Reads the projects a caller's access depends on; without
        one, nothing is shared.
    :param monotonic: The clock the beta gate's cache ages by.
    :param beta_ready: Whether beta storage is ready on this server, asked by every beta
        path on top of the flag and the project's opt-in; ``None`` is always ready.
    """

    def __init__(
        self,
        storage_location: str,
        *,
        enabled_for: Callable[[str | None], bool],
        access_provider: ProjectAccessProvider,
        conversation_store: ConversationStore | None = None,
        session_owner: Callable[[Conversation], str | None] | None = None,
        project_store: ProjectStore | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        beta_ready: Callable[[], bool] | None = None,
    ) -> None:
        self._storage_location = storage_location
        self._enabled_for = enabled_for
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
        self._monotonic = monotonic
        self._beta_ready = beta_ready
        # (workspace, project) -> (owner, turned on, read at); see ``beta_open``.
        self._gate_cache: OrderedDict[tuple[int, str], tuple[str | None, bool, float]] = (
            OrderedDict()
        )
        self._stop_beta_hooks: Callable[[], None] | None = None

    @property
    def conversation_store(self) -> ConversationStore | None:
        """The session store used by gated beta callbacks."""
        return self._sessions

    @property
    def access_provider(self) -> ProjectAccessProvider:
        """The server's project access provider."""
        return self._access_provider

    def enabled_for(self, owner_id: str | None) -> bool:
        """Whether the ``factory`` flag is on for *owner_id*. Runs no query."""
        return self._enabled_for(owner_id)

    def project_active(self, project: Project) -> bool:
        """Whether *project* is a Factory project right now. Runs no query."""
        return factory_turned_on(project.config) and self._enabled_for(project.user_id)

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

    # ── Beta gate ───────────────────────────────────────────────────────────

    def beta_ready(self) -> bool:
        """Whether beta storage is ready on this server, as the deployment reports it."""
        return self._beta_ready is None or self._beta_ready()

    def beta_open(self, scope_id: str) -> bool:
        """The beta tier's scoped gate: whether beta work may run now for *scope_id* (bare hex).

        A project's gate is open while it's a Factory project (:meth:`project_active`)
        and beta storage is ready. Its opt-in and owner come from a primary-key read at
        most once every :data:`BETA_GATE_TTL_SECONDS` per pod, while the flag, which
        holds the kill switch, is asked on every call, so turning Factory off closes the
        gate at once. A reserved scope's gate is open while Factory is on for the caller
        in scope and beta storage is ready.
        """
        from omnigent.factory.beta.store import is_reserved_scope

        if is_reserved_scope(scope_id):
            return self._enabled_for(current_account_user()) and self.beta_ready()
        key = (current_workspace_id(), scope_id)
        with self._lock:
            entry = self._gate_cache.get(key)
            if entry is not None:
                self._gate_cache.move_to_end(key)
        if entry is None or self._monotonic() - entry[2] >= BETA_GATE_TTL_SECONDS:
            project = self.project(scope_id)
            active = project is not None and self.project_active(project)
        else:
            owner_id, turned_on, _ = entry
            active = turned_on and self._enabled_for(owner_id)
        return active and self.beta_ready()

    def _remember(self, project_id: str, project: Project | None) -> None:
        """Note for the beta gate what a read found; ``None`` closes it until the next read."""
        parsed = parse_id(project_id)
        if parsed is None:
            return
        owner_id = project.user_id if project is not None else None
        turned_on = project is not None and factory_turned_on(project.config)
        key = (current_workspace_id(), parsed)
        with self._lock:
            self._gate_cache[key] = (owner_id, turned_on, self._monotonic())
            self._gate_cache.move_to_end(key)
            if len(self._gate_cache) > BETA_GATE_CACHE_MAX:
                self._gate_cache.popitem(last=False)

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

        Registers nothing unless *enabled*, the server's background gate, is open; it's
        read without a user scope. Events can be dropped, and turn ends can repeat, so
        callbacks must be idempotent.
        """
        return self._add_hook(self._cost_callbacks, callback, enabled)

    def on_turn_end(
        self, callback: Callable[[SessionTurnEnd], None], *, enabled: Callable[[], bool]
    ) -> Callable[[], None]:
        """Call *callback*, off the request path, when a turn in a Factory session ends.

        Registers nothing unless *enabled*, the server's background gate, is open; it's
        read without a user scope. Each event carries its owner, so the owner's flag
        can be checked before any read. Turn ends can repeat, so callbacks must be idempotent.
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

    def stored_turn_end(
        self, session_id: str, owner_id: str | None, status: str, store: ConversationStore
    ) -> None:
        """Check the supplied owner's flag before loading the session and its owner."""
        if not self._turn_callbacks:
            return
        with account_authority_scope(owner_id, account_generation(owner_id) if owner_id else None):
            if not self._enabled_for(owner_id):
                return
            conversation = store.get_conversation(session_id)
            if conversation is None or conversation.project_id is None:
                return
            owner = store.get_session_owner_authority(
                conversation.root_conversation_id, owner_only=True
            )
        # Recheck the canonical owner in case the session has changed ownership.
        with account_authority_scope(
            owner.user_id if owner else None, owner.generation if owner else None
        ):
            self.turn_end(conversation, owner.user_id if owner else None, status)

    def turn_end(self, conversation: Conversation, owner_id: str | None, status: str) -> None:
        """Check the event owner's flag before any read on the hook worker."""
        with account_authority_scope(owner_id, account_generation(owner_id) if owner_id else None):
            if self._turn_callbacks and self.session_active(conversation, owner_id):
                self._run_hooks(
                    self._turn_callbacks, SessionTurnEnd(conversation, owner_id, status)
                )

    @staticmethod
    def _run_hooks(callbacks: list[Callable[[_EventT], None]], event: _EventT) -> None:
        for callback in tuple(callbacks):
            try:
                callback(event)
            except Exception:
                _logger.exception("A Factory session hook failed")

    def identity_session_fields(
        self, project: Project, identity_id: str, *, explicit: Collection[str]
    ) -> tuple[str, dict[str, Any]]:
        """The identity to start a session as in *project*, and the create fields it sets.

        The caller has already loaded *project* as its owner.

        :raises OmnigentError: ``INVALID_INPUT`` when the project hasn't turned Factory
            on or the overrides can't apply; ``NOT_FOUND`` without the identity.
        """
        if not self.project_active(project):
            raise OmnigentError(
                "This project hasn't turned Factory on", code=ErrorCode.INVALID_INPUT
            )
        identity = self.identities.get_identity(project.id, identity_id)
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        return identity.id, identity_create_fields(identity.session_overrides, explicit=explicit)

    def _sharing_on_for(self, user_id: str | None) -> TypeGuard[str]:
        """Whether *user_id* may get access through others' projects. Runs no query."""
        if not user_id or user_id in (RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC):
            return False
        return self._project_store is not None and self._enabled_for(user_id)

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
        after: str | None = None
        while True:
            page = self._access_provider.grants(project, after=after, limit=MAX_LEVELS_BATCH)
            if any(
                grant.user_id != user_id and grant.level in (LEVEL_EDIT, LEVEL_MANAGE)
                for grant in page.items
            ):
                return True
            if page.next_cursor is None:
                return False
            after = page.next_cursor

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
        project = reader.get(project_id)
        self._remember(project_id, project)
        return project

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
        """The beta store, on its own small pool, opened on first use, behind :meth:`beta_open`."""

        def build() -> SqlAlchemyBetaFactoryStore:
            from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

            return SqlAlchemyBetaFactoryStore(self._storage_location, gate=self.beta_open)

        return self._store("beta", build)

    def mount_beta(self, app: FastAPI, *, auth_provider: AuthProvider | None) -> None:
        """Mount the beta features' routes and serve their tools. Runs no query.

        Every route answers 404 while the gate is closed. The tools are served through
        one provider, registered only when some feature has a tool.
        """
        from omnigent.factory.beta import routes, tools

        routes.mount(app, auth_provider)
        if tools.TOOLS:
            self.register_tool_provider(tools.BetaToolProvider(self))

    def start_beta_hooks(self) -> None:
        """Join the beta features' session callbacks, whatever the flags say now: each
        event passes :meth:`beta_open` before they run, so a server that starts with
        Factory off still reacts once it's on. Starting again before :meth:`close` adds
        nothing; call it from the server's startup, not concurrently."""
        from omnigent.factory.beta import hooks

        if self._stop_beta_hooks is None:
            self._stop_beta_hooks = hooks.register(self)

    def delete_project_data(self, project: Project) -> bool:
        """Remove *project*'s Factory data before the project row is deleted.

        It runs when Factory is on for the owner and the project has a Factory
        namespace, whether or not it's turned on, so a project that was turned off
        leaves no rows behind. Each store is cleared in bounded batches; beta rows a
        call doesn't reach are left to the deleted-project sweep. The beta gate closes
        for the project first, and every kind's cleaner runs before its own rows go.

        :returns: ``False`` when tickets remain after this call's batches, so the
            caller must keep the project row and try again; otherwise ``True``.
        """
        if FACTORY_CONFIG_KEY not in project.config or not self._enabled_for(project.user_id):
            return True
        for _ in range(PROJECT_DELETE_MAX_BATCHES):
            if not self.tickets.delete_project_tickets(project.id):
                break
        else:
            if self.tickets.list_tickets(project.id, limit=1).items:
                return False
        self.identities.delete_project_identities(project.id)
        self._access_provider.on_project_deleted(project)
        self._remember(project.id, None)
        from omnigent.factory.beta import cleanup

        cleanup.delete_project(self.beta, project.id, max_batches=PROJECT_DELETE_MAX_BATCHES)
        return True

    def start_beta_retention(self, *, enabled: Callable[[], bool]) -> asyncio.Task[None] | None:
        """Start beta retention when *enabled*, the server's background gate, is open,
        else return ``None``. It takes no arguments and needs no user or workspace scope.
        """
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

        Start it only while *enabled*, the server's background gate, is open; it's asked
        again before each run, so closing the gate stops the work at the next run.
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
        stop_beta, self._stop_beta_hooks = self._stop_beta_hooks, None
        if stop_beta is not None:
            stop_beta()
        with self._lock:
            unregister, self._unregister_hooks = self._unregister_hooks, None
        if unregister is not None:
            unregister()
        beta = self._stores.get("beta")
        if beta is not None:
            beta.close()
