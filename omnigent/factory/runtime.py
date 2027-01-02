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
import json
import logging
import math
import os
import socket
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import batched
from typing import TYPE_CHECKING, Any, Generic, Literal, NamedTuple, Protocol, TypeGuard, TypeVar

from omnigent.db.account_authority import (
    account_authority_scope,
    account_generation,
    current_account_user,
)
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker, now_epoch
from omnigent.debug_logging import debug_event
from omnigent.entities import Agent, Conversation, Project, ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.agent_rules import (
    agent_owner,
    require_agent_keeps_approval,
    resolved_agent,
    usable_by_identities,
)
from omnigent.factory.background import OwnedProjects, ProjectFilter, ProjectOwnership
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    ROUTER_SETTING,
    ProjectIdentity,
    SqlAlchemyProjectIdentityStore,
    api_identity_id,
    identity_key,
    parse_id,
    retired_identities,
)
from omnigent.factory.project_settings import (
    SqlAlchemyFactorySettingsStore,
    factory_enabled,
    factory_settings,
    team_project,
)
from omnigent.factory.role_launch import role_requires_approval
from omnigent.factory.seen import SqlAlchemyFactorySeenStore
from omnigent.factory.session_ids import UUID_SESSION_IDS, SessionIdCodec
from omnigent.factory.session_overlay import identity_create_fields, identity_launch_labels
from omnigent.factory.slack_trigger import ManagerPlacement, PreparedManagerSession
from omnigent.factory.ticket_activity_forward import TicketActivityForwarder
from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore, Ticket, TicketEvent
from omnigent.planes.api import CostEvent, SessionEvents, TicketWrites, TurnEndedEvent
from omnigent.planes.http_client import _record_kept_role_session
from omnigent.planes.session_events import SessionEventSender
from omnigent.server.auth import RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC
from omnigent.server.feature_flags import DeploymentGate
from omnigent.server.session_hooks import TurnTokens, register_session_hooks
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    DeletedConversation,
)
from omnigent.stores.project_store import FACTORY_CONFIG_KEY, ProjectStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    MAX_LEVELS_BATCH,
    Grant,
    Page,
    ProjectAccessProvider,
)
from omnigent.util.dedicated_executor import DedicatedExecutor
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, is_session_closed

if TYPE_CHECKING:
    from fastapi import FastAPI, Request
    from sqlalchemy.orm import Session

    from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
    from omnigent.factory.file_lifecycle import FactoryFileLifecycle
    from omnigent.factory.team import FactoryTeam
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.auth import AuthProvider
    from omnigent.stores import AgentStore
    from omnigent.stores.artifact_store import ArtifactStore
    from omnigent.stores.comment_store import CommentStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.file_store import FileStore
    from omnigent.stores.permission_store import PermissionStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

_ROLE_FINISH_TTL = 600.0
_ROLE_FINISH_LIMIT = 1024
_ROLE_LINEAGE_MAX = 32
COORDINATION_LABEL_KEYS = (
    SIDE_CHAT_SOURCE_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
)
#: The labels that say whether a session still works as its identity.
LIVE_IDENTITY_LABEL_KEYS = (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    CLOSED_LABEL_KEY,
)

#: Most ticket batches one project delete removes, so a delete request stays bounded.
PROJECT_DELETE_MAX_BATCHES = 50
#: Seconds between beta retention runs (the expiry purge, then the deleted-project sweep).
BETA_RETENTION_INTERVAL_SECONDS = 600.0
#: Most project ids one ``shared_with_me`` call asks for.
SHARED_PROJECT_PAGE = 100
#: Most ``shared_with_me`` calls one page makes; the rest is left to the next page.
SHARED_PROJECT_CALLS = 3
#: The most pages of grants the agent-write guard reads. If more remain, it treats
#: the project as shared.
SHARES_INPUT_MAX_PAGES = 10
_SESSION_LEVELS = frozenset({LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE})
#: How long the beta gate trusts a project's opt-in and owner before reading them again.
BETA_GATE_TTL_SECONDS = 5.0
#: Most projects the beta gate remembers on a pod; the least recently used go first.
BETA_GATE_CACHE_MAX = 10_000


_EventT = TypeVar("_EventT")


@dataclass(frozen=True, eq=False)
class _SessionCallback(Generic[_EventT]):
    callback: Callable[[_EventT], None]
    eligible: Callable[[], bool] | None

    def is_eligible(self) -> bool:
        try:
            return self.eligible is None or contextvars.Context().run(self.eligible)
        except Exception:
            _logger.exception("Couldn't check Factory session hook eligibility")
            return False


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


_PARENT_PROJECT_OWNERS: contextvars.ContextVar[dict[str, str | None] | None] = (
    contextvars.ContextVar("factory_parent_project_owners", default=None)
)


@contextmanager
def capture_parent_project(request: Request) -> Iterator[None]:
    """Reuse the active project checked for a collaborator during parent authorization."""
    owners: dict[str, str | None] = {}
    token = _PARENT_PROJECT_OWNERS.set(owners)
    try:
        yield
    finally:
        _PARENT_PROJECT_OWNERS.reset(token)
    request.state.parent_project_owners = owners


_TICKET_WRITE_CHANGES: contextvars.ContextVar[list[TicketActivityChange] | None] = (
    contextvars.ContextVar("factory_ticket_write_changes", default=None)
)


@contextmanager
def collect_ticket_writes() -> Iterator[list[TicketActivityChange]]:
    """Collect the ticket writes this context records, for work to run after its response.

    Worker threads started from this context share the list, so writes made in
    ``asyncio.to_thread`` are collected too.
    """
    changes: list[TicketActivityChange] = []
    token = _TICKET_WRITE_CHANGES.set(changes)
    try:
        yield changes
    finally:
        _TICKET_WRITE_CHANGES.reset(token)


@dataclass
class _SessionReads:
    runtime: FactoryRuntime
    label_keys: tuple[str, ...]
    owners: dict[tuple[int, str], str | None] = field(default_factory=dict)
    active_projects: dict[tuple[int, str], Project] = field(default_factory=dict)


_SESSION_READS: contextvars.ContextVar[_SessionReads | None] = contextvars.ContextVar(
    "factory_session_reads", default=None
)


def factory_background_context() -> contextvars.Context:
    """Keep workspace and authority while dropping operation-local session read state."""
    context = contextvars.copy_context()
    context.run(_SESSION_READS.set, None)
    return context


@dataclass(frozen=True)
class TicketActivityChange:
    """A committed ticket write; a hint to recheck authorized state.

    :param events: The events the write recorded, when its writer has them. The
        project plane plans these right after commit; other listeners ignore them.
    :param push_only: Whether only the write's push delivers it. No ticket listener sees
        such a change and it records no automation occurrence, so a write that moves many
        tickets at once (a stage edit) adds no per-ticket automation matching.
    """

    workspace_id: int
    project_id: str
    ticket_id: str
    position: int
    events: tuple[TicketEvent, ...] = ()
    push_only: bool = False


@dataclass(frozen=True)
class TicketActivityHint:
    """Post-commit activity hint for open updates sockets, never ticket-event listeners.

    A hint also goes out when access to a project changes (a share granted or revoked,
    Factory turned on or off, the project deleted), naming the whole project, so open
    sockets recheck access once instead of polling for it.

    :param ticket_ids: The tickets, or ``None`` for every ticket of the project.
    :param remote: Whether another server sent it through :meth:`FactoryRuntime.
        ticket_activity_received`. A deployment that forwards hints to other servers
        forwards only local ones, so a hint never loops back.
    """

    workspace_id: int
    project_id: str
    ticket_ids: frozenset[str] | None
    remote: bool = False


def _tell_activity(runtime: Any, hint: TicketActivityHint) -> None:
    with runtime._lock:
        listeners = tuple(runtime._activity_listeners) + tuple(
            runtime._activity_by_project.get((hint.workspace_id, hint.project_id), ())
        )
    for listener in listeners:
        try:
            listener(hint)
        except Exception:
            _logger.exception("A Factory ticket activity listener failed")


@dataclass(frozen=True)
class SettingsHint:
    """Post-commit hint that a project's Factory settings were written on this server.

    :param workspace_id: The workspace the write ran in.
    :param project_id: The project whose settings may have changed.
    """

    workspace_id: int
    project_id: str


def _tell_settings(runtime: Any, hint: SettingsHint) -> None:
    with runtime._lock:
        listeners = tuple(runtime._settings_listeners)
    for listener in listeners:
        try:
            listener(hint)
        except Exception:
            _logger.exception("A Factory settings listener failed")


@dataclass(frozen=True)
class IdentityStart:
    """What starting a session as an identity needs.

    :param identity_id: The identity's stored id.
    :param fields: The create fields its overrides set.
    :param active_session_id: Its active session when this was read, so binding the
        new session can check that no other start bound one meanwhile.
    :param project_agent_harness: Project harness resolved during unlocked preflight.
    :param project_agents: Project-agent lookups already resolved, including misses.
    """

    identity_id: str
    fields: dict[str, Any]
    active_session_id: str | None
    project_agent_harness: str | None = None
    project_agents: dict[str, Agent | None] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionCostDelta:
    """A priced turn's cost in a Factory session."""

    conversation: Conversation
    owner_id: str | None
    delta_usd: float
    day: int | None = None
    micro_usd: int | None = None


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
        *,
        request: Request | None = None,
    ) -> dict[str, Any]:
        """Run one of its tools for *actor*, the caller policies see (``{"run_as": ...}``).

        :param request: The gateway request the call arrived on, for tools that go
            through the server's own request handling, such as session create.
        :returns: ``{"result": {"output": str}, "isError": bool}``.
        """
        ...


class _ProjectReader:
    """Reads a project by id in the current workspace, whoever owns it, with its owning team."""

    def __init__(self, storage_location: str) -> None:
        self._session = make_named_managed_session_maker(
            get_or_create_engine(storage_location), query_name_prefix="omnigent.factory.runtime"
        )

    def get(self, project_id: str) -> Project | None:
        from sqlalchemy.orm import undefer

        parsed = parse_id(project_id)
        if parsed is None:
            return None
        with self._session("select_factory_project") as session:
            row = session.get(
                SqlProject,
                (current_workspace_id(), parsed),
                options=[undefer(SqlProject.owner_team)],
            )
            return team_project(row) if row is not None else None

    def get_many(self, project_ids: Iterable[str]) -> dict[str, Project]:
        """Read distinct project primary keys in the current workspace for any owner."""
        from sqlalchemy import select
        from sqlalchemy.orm import undefer

        parsed = {value for project_id in project_ids if (value := parse_id(project_id))}
        if not parsed:
            return {}
        with self._session("select_factory_projects") as session:
            rows = session.scalars(
                select(SqlProject)
                .options(undefer(SqlProject.owner_team))
                .where(
                    SqlProject.workspace_id == current_workspace_id(), SqlProject.id.in_(parsed)
                )
            )
            return {row.id: team_project(row) for row in rows}


IDENTITY_START_TIMEOUT_SECONDS = 300


def _session_ended(project_id: str, identity_id: str, session: Conversation) -> bool:
    """Whether *session* is archived or closed, left the project, or lost its identity label."""
    return (
        session.archived
        or is_session_closed(session.labels, session.title, conversation_id=session.id)
        or session.project_id != project_id
        or (session.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY) != identity_id
    )


def _start_lapsed(session: Conversation, now: int) -> bool:
    """Whether the identity start behind *session* was abandoned or timed out."""
    pending = session.labels.get(PROJECT_IDENTITY_PENDING_LABEL_KEY)
    return pending == "abandoned" or (
        pending == "1" and now - session.created_at >= IDENTITY_START_TIMEOUT_SECONDS
    )


def _live_for(project_id: str, identity_id: str, session: Conversation, now: int) -> bool:
    """The read-only rule: whether *session* still works as *identity_id* in *project_id*."""
    return not _session_ended(project_id, identity_id, session) and not _start_lapsed(session, now)


@dataclass(eq=False)
class RoleStartReport:
    """What a late start has reported, shared by the attempts that joined it."""

    succeeded: bool = False
    failed: bool = False


def role_session_event(
    event_name: str,
    *,
    project_id: str,
    identity_id: str,
    session_id: str | None = None,
    trigger: str,
    error: Exception | None = None,
    **attributes: str,
) -> dict[str, object]:
    """Name a role lifecycle event using only ids and bounded categories."""
    if error is not None:
        attributes["error_class"] = (
            str(error.code)
            if isinstance(error, OmnigentError)
            else "timeout"
            if isinstance(error, TimeoutError)
            else "unexpected"
        )
    normalized_identity_id = identity_key(identity_id)
    if normalized_identity_id is not None:
        attributes["identity_id"] = normalized_identity_id
    return debug_event(
        event_name,
        session_id=session_id,
        project_id=project_id,
        role_kind="lead" if normalized_identity_id == LEAD_IDENTITY_UUID else "role",
        trigger=trigger,
        **attributes,
    )


class RoleMemoryGuidance(NamedTuple):
    """A role's launch-only checkpoint and shared memory index."""

    checkpoint: str | None = None
    index: str | None = None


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
    :param authenticated: Whether an intake request must resolve a signed-in person.
    :param project_store: Reads the projects a caller's access depends on; without
        one, nothing is shared.
    :param agent_store: Reads the agents identities run and keeps project agents;
        without one, identity sessions can't start.
    :param agent_cache: Reads those agents' specs.
    :param artifact_store: Holds agent bundles and project file bytes.
    :param file_store: Keeps project file rows under each project's files scope.
    :param comment_store: Keeps review comments on project files, keyed by the files scope.
    :param monotonic: The clock the beta gate's cache ages by.
    :param session_ids: Deployment session-id codec, resolved when each store opens.
    :param beta_ready: Whether beta storage is ready on this server, asked by every beta
        path on top of the flag and the project's opt-in; ``None`` is always ready.
    :param background_enabled: Query-free deployment-wide gate for usage callbacks.
        Without one, callbacks use ``may_be_enabled``.
    :param factory_tables_ready: Whether project deletion may use Factory tables.
        The server shares the project store's readiness snapshot. None means True.
    :param sql_grants_ready: Whether deletion may clean up SQL grants and member markers.
        None follows factory_tables_ready.
    :param ticket_numbers_ready: Whether stable ticket-number storage is ready.
        None follows factory_tables_ready.
    :param register_session_delete_hook: Register where this process owns session deletes.
    :param ticket_writes: Optional project-plane writer for agent ticket actions.
    :param ticket_writes_enabled: Live deployment gate; off keeps the existing local actions.
    """

    def __init__(
        self,
        storage_location: str,
        *,
        enabled_for: Callable[[str | None], bool],
        access_provider: ProjectAccessProvider,
        may_be_enabled: Callable[[], bool] | None = None,
        conversation_store: ConversationStore | None = None,
        permission_store: PermissionStore | None = None,
        session_owner: Callable[[Conversation], str | None] | None = None,
        authenticated: bool = True,
        project_store: ProjectStore | None = None,
        agent_store: AgentStore | None = None,
        agent_cache: AgentCache | None = None,
        scheduled_task_store: ScheduledTaskStore | None = None,
        artifact_store: ArtifactStore | None = None,
        file_store: FileStore | None = None,
        comment_store: CommentStore | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        beta_ready: Callable[[], bool] | None = None,
        background_enabled: Callable[[], bool] | None = None,
        session_ids: Callable[[], SessionIdCodec] | None = None,
        factory_tables_ready: Callable[[], bool] | None = None,
        sql_grants_ready: Callable[[], bool] | None = None,
        ticket_numbers_ready: Callable[[], bool] | None = None,
        owner_handoffs_enabled: Callable[[], bool] | None = None,
        register_session_delete_hook: bool = True,
        ticket_writes: TicketWrites | None = None,
        ticket_writes_enabled: DeploymentGate = False,
    ) -> None:
        self.ticket_writes = ticket_writes
        self.ticket_writes_enabled = ticket_writes_enabled
        self._storage_location = storage_location
        self._tables_ready = factory_tables_ready or (lambda: True)
        self._sql_grants_ready = sql_grants_ready or self.tables_ready
        self._ticket_numbers_ready = ticket_numbers_ready or self.tables_ready
        self._owner_handoffs_enabled = owner_handoffs_enabled or (lambda: False)
        self._session_ids = session_ids or (lambda: UUID_SESSION_IDS)
        self.slack_manager_tasks: Callable[[], Any] = lambda: None
        # Whether a running persistent scheduler purges deleted tasks' history.
        self.slack_manager_history_purged: Callable[[], bool] = lambda: False
        self.slack_manager_permissions: Any = None
        self.slack_manager_executor = DedicatedExecutor(
            max_workers=4, thread_name_prefix="factory-slack-manager"
        )
        self.slack_manager_loop: asyncio.AbstractEventLoop | None = None
        # Called as (owner, host_id, project_id, execution_target, *, team), with the team
        # its caller read for the request.
        self.slack_manager_check_host: Callable[..., Awaitable[ManagerPlacement | None]] | None = (
            None
        )
        self.slack_manager_create_session: (
            Callable[[ScheduledTask, Project], PreparedManagerSession] | None
        ) = None
        # Terminates the sandbox under a watcher's own automation host; refuses any other host.
        self.slack_manager_teardown: Callable[[ScheduledTask], None] | None = None
        self.slack_manager_session_problem: (
            Callable[[ScheduledTask, Conversation], tuple[str, str] | None] | None
        ) = None
        self.slack_manager_preflight: Callable[..., str | None] | None = None
        # Reads a watcher's first-start marker on its link, or updates it while it holds.
        self.slack_manager_first_start: Callable[..., bool] | None = None
        # Stops naming a replaced manager's checkpoint once its replacement's prompt went in.
        self.slack_manager_clear_checkpoint: Callable[[tuple[str, str], str], None] | None = None
        # The Lead's steps to post to (router, channel, as @omni); empty means none there.
        self.slack_reply_instructions: Callable[[Conversation, str, bool], str | None] | None = (
            None
        )
        # The deployment's verified team for a project, read only through project_team().
        # It may make bounded blocking reads, so a caller on the event loop runs it in a
        # worker thread. ``None`` makes every project personal; a raise never reads as one.
        self.factory_team: Callable[[Project], FactoryTeam | None] | None = None
        # Whether the deployment's Slack bot is in a channel, or None when it can't tell;
        # read only through require_bot_in_channel(), in a worker thread.
        self.slack_bot_in_channel: Callable[[Project, str], bool | None] | None = None
        self.agent_store = agent_store
        self.agent_cache = agent_cache
        self.scheduled_task_store = scheduled_task_store
        self.identity_spec_failures: dict[tuple[int, str], tuple[int, str]] = {}
        self.artifact_store = artifact_store
        self.file_store = file_store
        self.comment_store = comment_store
        self._enabled_for = enabled_for
        self._may_be_enabled = may_be_enabled
        self._background_enabled = background_enabled
        from omnigent.factory.backlog import RoleBacklog

        self.backlog = RoleBacklog()
        self.project_ownership = ProjectOwnership()
        self._access_provider = access_provider
        self._sessions = conversation_store
        self.permission_store = permission_store
        self._session_owner = session_owner
        self.authenticated = authenticated
        self._project_store = project_store
        self._lock = threading.Lock()
        self._stores: dict[str, Any] = {}
        self._tool_providers: list[FactoryToolProvider] = []
        self._working_state_provider: (
            Callable[[Project, ProjectIdentity], RoleMemoryGuidance] | None
        ) = None
        self._cost_callbacks: list[_SessionCallback[SessionCostDelta]] = []
        self._turn_callbacks: list[_SessionCallback[SessionTurnEnd]] = []
        self._ticket_listeners: list[Callable[[TicketActivityChange], None]] = []
        self._activity_listeners: list[Callable[[TicketActivityHint], None]] = []
        self._settings_listeners: list[Callable[[SettingsHint], None]] = []
        # (workspace, project) -> the project-scoped listeners watching it, in insertion order.
        self._activity_by_project: dict[
            tuple[int, str], dict[Callable[[TicketActivityHint], None], None]
        ] = {}
        self._activity_projects_of: dict[
            Callable[[TicketActivityHint], None], frozenset[tuple[int, str]]
        ] = {}
        self._unregister_hooks: Callable[[], None] | None = None
        self._monotonic = monotonic
        self._beta_ready = beta_ready
        # (workspace, project) -> (owner, turned on, read at); see ``beta_open``.
        self._gate_cache: OrderedDict[tuple[int, str], tuple[str | None, bool, float]] = (
            OrderedDict()
        )
        self._stop_beta_hooks: Callable[[], None] | None = None
        self._project_loop_restarts = 0
        # Set while the server shuts down, so a late cost callback can't start a new buffer.
        self._cost_buffer_closed = False
        self._session_event_sender: SessionEventSender | None = None
        self._role_finishers: dict[tuple[Any, ...], asyncio.Task[None]] = {}
        self._role_finishers_closed = False
        # Loop-owned, like the finisher tasks: read and claimed only on the event loop.
        self._role_start_reports: dict[tuple[Any, ...], RoleStartReport] = {}
        self._unregister_delete = (
            conversation_store.on_delete(self._sessions_deleted)
            if register_session_delete_hook
            and conversation_store is not None
            and self.may_be_enabled()
            else None
        )

    def record_identity_session_started(
        self,
        *,
        project_id: str,
        user_id: str | None,
        identity_id: str,
        session_id: str,
        created: bool,
        trigger: str,
    ) -> None:
        _logger.info(
            "Factory role session started",
            extra=role_session_event(
                "factory_role_session_started" if created else "factory_role_session_resumed",
                project_id=project_id,
                identity_id=identity_id,
                session_id=session_id,
                trigger=trigger,
            ),
        )
        self.queue_usage(
            "session.started",
            project_id=project_id,
            user_id=user_id,
            session_id=session_id,
            subject_id=identity_key(identity_id) or identity_id,
        )

    def role_start_report(self, key: tuple[Any, ...]) -> RoleStartReport | None:
        """The report shared with the late finisher that owns *key*, if one runs."""
        return self._role_start_reports.get(key)

    def claim_role_start_report(self, report: RoleStartReport | None, *, succeeded: bool) -> bool:
        """Whether to report this outcome of a late start its finisher and retries share.

        A success reports once, even after the finisher failed; a failure only before one.
        """
        if report is None:
            return True
        if report.succeeded:
            return False
        if succeeded:
            report.succeeded = True
            return True
        if report.failed:
            return False
        report.failed = True
        return True

    def finish_role_start(
        self,
        key: tuple[Any, ...],
        finish: Callable[[], Awaitable[None]],
        *,
        trigger: str = "automatic",
        report: RoleStartReport | None = None,
    ) -> Literal["finishing", "owned", "unavailable"]:
        """Own one late adoption per scoped start key for at most the join window.

        ``owned`` means an earlier attempt's finisher already owns the key and reports it.
        A supplied report keeps a replacement finisher's outcomes shared with earlier attempts.
        """
        with self._lock:
            if key in self._role_finishers:
                return "owned"
            if not self._role_finishers_closed and len(self._role_finishers) < _ROLE_FINISH_LIMIT:
                report = self._role_start_reports[key] = report or RoleStartReport()
                self._role_finishers[key] = asyncio.create_task(
                    self._finish_role_start(key, finish, trigger=trigger, report=report)
                )
                return "finishing"
        _record_kept_role_session()
        _logger.warning("Role-start finisher unavailable for %s", key[-1])
        return "unavailable"

    async def _finish_role_start(
        self,
        key: tuple[Any, ...],
        finish: Callable[[], Awaitable[None]],
        *,
        trigger: str = "automatic",
        report: RoleStartReport | None = None,
    ) -> None:
        try:
            async with asyncio.timeout(_ROLE_FINISH_TTL):
                await finish()
        except TimeoutError as exc:
            _record_kept_role_session()
            _logger.warning(
                "Role-start finisher expired for %s",
                key[-1],
                extra=role_session_event(
                    "factory_role_session_start_failed",
                    project_id=key[1],
                    identity_id=key[2],
                    trigger=trigger,
                    error=exc,
                )
                if self.claim_role_start_report(report, succeeded=False)
                else None,
            )
        except Exception as exc:
            _logger.warning(
                "Late role start failed for %s",
                key[-1],
                exc_info=True,
                extra=role_session_event(
                    "factory_role_session_start_failed",
                    project_id=key[1],
                    identity_id=key[2],
                    trigger=trigger,
                    error=exc,
                )
                if self.claim_role_start_report(report, succeeded=False)
                else None,
            )
        finally:
            with self._lock:
                self._role_finishers.pop(key, None)
                self._role_start_reports.pop(key, None)

    async def stop_role_starts(self) -> None:
        """Cancel and join late adoptions before closing the session receiver."""
        with self._lock:
            self._role_finishers_closed = True
            tasks = list(self._role_finishers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _sessions_deleted(self, conversations: Sequence[DeletedConversation]) -> None:
        """Release role bindings held by deleted sessions."""
        if not self.may_be_enabled() or not self.tables_ready():
            return
        codec = self._session_ids()
        active_projects: dict[str, bool] = {}
        for deleted in conversations:
            identity_id = deleted.labels.get(PROJECT_IDENTITY_LABEL_KEY)
            project_id = deleted.project_id
            if identity_id is None or project_id is None:
                continue
            if project_id not in active_projects:
                project = self.project(project_id, refresh_gate=False)
                active_projects[project_id] = project is not None and self.project_active(project)
            if active_projects[project_id]:
                if self._sessions is None or self._sessions.has_stored_conversation(deleted.id):
                    continue
                # Core emits database ids; the bounded compare-and-set accepts public ids.
                self.identities.release_active_session(
                    project_id, identity_id, codec.to_public(deleted.id)
                )

    @property
    def conversation_store(self) -> ConversationStore | None:
        """The session store used by gated beta callbacks."""
        return self._sessions

    def register_working_state_guidance(
        self, provider: Callable[[Project, ProjectIdentity], RoleMemoryGuidance]
    ) -> Callable[[], None]:
        """Register beta's role-memory reader without importing it at the call site."""
        with self._lock:
            self._working_state_provider = provider

        def stop() -> None:
            with self._lock:
                if self._working_state_provider is provider:
                    self._working_state_provider = None

        return stop

    def working_state_guidance(self, project: Project, identity: ProjectIdentity) -> str | None:
        """Read a verified role's state after its caller checked the project gate."""
        parts = self.role_memory_guidance(project, identity)
        return "\n\n".join(block for block in parts if block) or None

    def role_memory_guidance(
        self, project: Project, identity: ProjectIdentity
    ) -> RoleMemoryGuidance:
        """Read the checkpoint and index together after the caller checked the project gate."""
        with self._lock:
            provider = self._working_state_provider
        if (
            provider is None
            or not self.may_be_enabled()
            or not self.enabled_for(project.user_id)
            or not self.beta_ready()
        ):
            return RoleMemoryGuidance()
        try:
            return provider(project, identity)
        except Exception as error:  # noqa: BLE001 - Optional state must not suppress startup text.
            _logger.warning(
                "Couldn't read Factory working state for role %s in project %s (%s)",
                identity.id,
                project.id,
                type(error).__name__,
            )
            return RoleMemoryGuidance()

    @contextmanager
    def bounded_session_reads(
        self, label_keys: tuple[str, ...], *, active_projects: Sequence[Project] = ()
    ) -> Iterator[None]:
        """Project session reads and reuse ownership and already-active projects per operation."""
        reads = _SessionReads(self, label_keys)
        reads.active_projects.update(
            ((current_workspace_id(), project.id), project) for project in active_projects
        )
        token = _SESSION_READS.set(reads)
        try:
            yield
        finally:
            _SESSION_READS.reset(token)

    def session_conversation(
        self, session_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        """Read a session, honoring an operation's optional bounded projection."""
        if self._sessions is None:
            return None
        reads = _SESSION_READS.get()
        if label_keys is None and reads is not None and reads.runtime is self:
            label_keys = reads.label_keys
        if label_keys is None:
            return self._sessions.get_conversation(session_id)
        return self._sessions.get_conversation(session_id, label_keys=label_keys)

    def owner_of_session(self, conversation: Conversation) -> str | None:
        """Resolve ownership using the current operation's session-owner policy."""
        reads = _SESSION_READS.get()
        if reads is not None and reads.runtime is self:
            if self._sessions is None or not self.authenticated:
                return None
            key = (current_workspace_id(), conversation.root_conversation_id)
            if key not in reads.owners:
                owner = self._sessions.get_session_owner_bounded(conversation.root_conversation_id)
                if not owner.complete:
                    raise OmnigentError(
                        "The session owner cannot be resolved within the grant limit",
                        code=ErrorCode.FORBIDDEN,
                    )
                reads.owners[key] = owner.user_id
            return reads.owners[key]
        return self._session_owner(conversation) if self._session_owner is not None else None

    @property
    def access_provider(self) -> ProjectAccessProvider:
        """The server's project access provider."""
        return self._access_provider

    def enabled_for(self, owner_id: str | None) -> bool:
        """Whether the ``factory`` flag is on for *owner_id*. Runs no query."""
        return self._enabled_for(owner_id)

    def tables_ready(self) -> bool:
        """Whether project deletion may use Factory tables."""
        return self._tables_ready()

    def record_usage(
        self,
        name: str,
        *,
        project_id: str,
        user_id: str | None = None,
        session_id: str | None = None,
        subject_id: str | None = None,
        props: dict[str, Any] | None = None,
        author: str | None = None,
        event_id: str | None = None,
        created_at: int | None = None,
    ) -> None:
        """Record optional usage without failing the caller; runs no query while off."""
        try:
            if not self.may_be_enabled() or not self.beta_ready():
                return
            from omnigent.factory.beta.usage import record

            record(
                self,
                name,
                project_id=project_id,
                user_id=user_id,
                session_id=session_id,
                subject_id=subject_id,
                props=props,
                author=author,
                event_id=event_id,
                created_at=created_at,
            )
        except Exception:
            _logger.warning("Couldn't record Factory usage", exc_info=True)

    def queue_usage(
        self,
        name: str,
        *,
        project_id: str,
        user_id: str | None = None,
        session_id: str | None = None,
        subject_id: str | None = None,
        props: dict[str, Any] | None = None,
        author: str | None = None,
    ) -> None:
        """Queue optional usage and its debug mirror without waiting for beta storage.

        *author* is a :func:`~omnigent.factory.access.author_kind`, logged but not stored.
        """
        try:
            if not self.may_be_enabled() or not self.beta_ready():
                return
            from omnigent.factory.beta.usage import (
                EVENT_PROPERTIES,
                UsageDelivery,
                clean_properties,
                count_dropped,
            )

            if name not in EVENT_PROPERTIES:
                return
            properties = clean_properties(name, props)
            created_at = int(time.time())
            if not self._lock.acquire(blocking=False):
                count_dropped("busy_lock")
                return
            try:
                if self._cost_buffer_closed:
                    return
                delivery = self._stores.get("usage_delivery")
                if delivery is None:
                    delivery = UsageDelivery()
                    self._stores["usage_delivery"] = delivery
                delivery.submit(
                    lambda: self.record_usage(
                        name,
                        project_id=project_id,
                        user_id=user_id,
                        session_id=session_id,
                        subject_id=subject_id,
                        props=properties,
                        author=author,
                        created_at=created_at,
                    )
                )
            finally:
                self._lock.release()
        except Exception:
            _logger.warning("Couldn't queue Factory usage", exc_info=True)

    def configure_slack_managers(self, app_state: Any) -> None:
        """Install lazy session adapters without opening Factory stores."""
        from omnigent.factory.slack_manager_sessions import configure_slack_managers

        configure_slack_managers(self, app_state)

    def may_be_enabled(self) -> bool:
        """Whether an unknown project owner could have Factory enabled. Runs no query."""
        return self._may_be_enabled is None or self._may_be_enabled()

    def background_enabled(self) -> bool:
        """Whether deployment-wide Factory usage callbacks may run. Runs no query."""
        return (
            self.may_be_enabled()
            if self._background_enabled is None
            else self._background_enabled()
        )

    def project_active(self, project: Project) -> bool:
        """Whether Factory is enabled for the owner and project, with a Lead witness."""
        return (
            self._enabled_for(project.user_id)
            and factory_enabled(project.config)
            and self.settings.lead_exists(project.id)
        )

    def session_active(self, conversation: Conversation, owner_id: str | None) -> bool:
        """Whether the session's project has Factory enabled for its project owner.

        The session owner's personal flag controls creation, not use of a shared
        project. A globally disabled deployment still runs no query.
        """
        del owner_id  # The project owner controls availability for every shared session.
        return self.session_events_open(conversation.project_id)

    def session_events_open(self, project_id: str | None) -> bool:
        """Use the existing project gate at enqueue time and again before sending."""
        return self.session_events_project(project_id) is not None

    def session_events_project(self, project_id: str | None) -> Project | None:
        """Resolve an active project once, retaining its owner for live flag checks."""
        if project_id is None or not self.may_be_enabled():
            return None
        project = self.project(project_id, refresh_gate=False)
        return project if self.refresh_project_gate(project_id, project) else None

    # ── Beta gate ───────────────────────────────────────────────────────────

    def owner_handoffs_enabled(self) -> bool:
        """Whether deployment has opted in after upgrading every owner-preserving writer."""
        return self._owner_handoffs_enabled()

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
            project = self.project(scope_id, refresh_gate=False)
            active = self.refresh_project_gate(scope_id, project)
        else:
            owner_id, turned_on, _ = entry
            active = turned_on and self._enabled_for(owner_id)
        return active and self.beta_ready()

    def refresh_project_gate(self, project_id: str, project: Project | None) -> bool:
        """Check activity once for the caller and the beta gate using the same project read."""
        parsed = parse_id(project_id)
        if parsed is None:
            return False
        turned_on = project is not None and self.project_active(project)
        owner_id = project.user_id if project is not None else None
        key = (current_workspace_id(), parsed)
        with self._lock:
            self._gate_cache[key] = (owner_id, turned_on, self._monotonic())
            self._gate_cache.move_to_end(key)
            if len(self._gate_cache) > BETA_GATE_CACHE_MAX:
                self._gate_cache.popitem(last=False)
        return turned_on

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
        *,
        request: Request | None = None,
    ) -> dict[str, Any]:
        for provider in tuple(self._tool_providers):
            if any(tool.get("name") == name for tool in provider.tools()):
                return await provider.call(conversation, name, arguments, actor, request=request)
        return {"result": {"output": f"Unknown Factory tool {name!r}"}, "isError": True}

    async def preflight_tool_request(
        self,
        request: Request,
        conversation: Conversation | None = None,
        actor: dict[str, str] | None = None,
        *,
        gate_only: bool = False,
    ) -> str | None:
        """Check foreign board gates and target access before tool policies run."""
        from omnigent.factory.access import project_access
        from omnigent.factory.board_reads import (
            core_project,
            preflight,
            require_open,
            require_reader,
        )

        try:
            body = await request.json()
        except ValueError:
            return None  # The gateway owns JSON-RPC validation.
        if not isinstance(body, dict) or body.get("method") != "tools/call":
            return None
        params = body.get("params")
        if not isinstance(params, dict) or params.get("name") not in (
            "project_board_read",
            "project_ticket_file",
        ):
            return None
        require_open(self)
        if gate_only:
            return None  # Target checks wait until the caller's runner binding is verified.
        arguments = params.get("arguments")
        target = arguments.get("project_id") if isinstance(arguments, dict) else None
        if conversation is None:
            if isinstance(target, str):
                try:
                    await asyncio.to_thread(core_project, self, target)
                except OmnigentError as exc:
                    if exc.code in (ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN):
                        return "Project not found"
                    raise
            return None
        await asyncio.to_thread(core_project, self, conversation.project_id)
        try:
            own, project = await asyncio.to_thread(
                preflight, self, conversation, target if isinstance(target, str) else ""
            )
            reading = params["name"] == "project_board_read"
            if reading:
                await asyncio.to_thread(require_reader, own, project)
            if not reading:
                from omnigent.factory.intake import authorize_person

                try:
                    await asyncio.to_thread(
                        authorize_person,
                        self,
                        conversation,
                        own,
                        project,
                        actor,
                    )
                except OmnigentError as exc:
                    if exc.code == ErrorCode.FORBIDDEN:
                        return exc.message
                    raise
            else:
                await asyncio.to_thread(
                    project_access,
                    self,
                    project.id,
                    own.user_id,
                )
        except OmnigentError as exc:
            if exc.code in (ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN):
                return "Project not found"
            raise
        return None

    # ── Session hooks ───────────────────────────────────────────────────────

    def start_session_events(self, receiver: SessionEvents) -> None:
        """Use a remote receiver instead of local callbacks in the session plane.

        All mode never calls this method, so its direct hooks keep their timing.
        The existing project gate still runs before anything enters the queue.
        """
        if not self.may_be_enabled() or self._session_event_sender is not None:
            return
        from omnigent.planes.inprocess import InProcessSessionEvents

        sender = SessionEventSender(
            receiver, enabled=self.session_events_open, fallback=InProcessSessionEvents(self)
        )
        sender.start()
        self._session_event_sender = sender
        with self._lock:
            if self._unregister_hooks is None:
                self._unregister_hooks = register_session_hooks(self)

    async def stop_session_events(self) -> None:
        """Stop the remote sender before closing the runtime."""
        sender = self._session_event_sender
        if sender is not None:
            await sender.stop()

    def on_cost_delta(
        self,
        callback: Callable[[SessionCostDelta], None],
        *,
        enabled: Callable[[], bool],
        eligible: Callable[[], bool] | None = None,
    ) -> Callable[[], None]:
        """Call *callback*, off the request path, for each priced turn in a Factory session.

        Registers nothing unless *enabled*, the server's background gate, is open; it's
        read without a user scope. Optional *eligible* is a read-free predicate checked
        without a user scope before event reads and delivery. Events can be dropped,
        so callbacks must be idempotent.
        """
        return self._add_hook(self._cost_callbacks, callback, enabled, eligible)

    def on_turn_end(
        self,
        callback: Callable[[SessionTurnEnd], None],
        *,
        enabled: Callable[[], bool],
        eligible: Callable[[], bool] | None = None,
    ) -> Callable[[], None]:
        """Call *callback*, off the request path, when a turn in a Factory session ends.

        The registration predicate is read once without a user scope. Callbacks that
        must follow gate changes register unconditionally and recheck their gate on
        each call. Optional *eligible* is a read-free predicate checked without a user
        scope before event reads and delivery; omitting it keeps a callback eligible.
        Every event passes the project gate before callbacks run. Turn ends can repeat,
        so callbacks must be idempotent.
        """
        return self._add_hook(self._turn_callbacks, callback, enabled, eligible)

    def _add_hook(
        self,
        callbacks: list[_SessionCallback[_EventT]],
        callback: Callable[[_EventT], None],
        enabled: Callable[[], bool],
        eligible: Callable[[], bool] | None,
    ) -> Callable[[], None]:
        if not contextvars.Context().run(enabled):
            return lambda: None
        registration = _SessionCallback(callback, eligible)
        # The first callback joins the server's session hooks; until then they stay idle.
        with self._lock:
            callbacks.append(registration)
            if self._unregister_hooks is None:
                self._unregister_hooks = register_session_hooks(self)

        def remove() -> None:
            with self._lock:
                if registration in callbacks:
                    callbacks.remove(registration)

        return remove

    def cost_delta(
        self, conversation: Conversation, owner_id: str | None, delta_usd: float
    ) -> None:
        """:class:`~omnigent.server.session_hooks.SessionHooks`: runs on the hook worker."""
        sender = self._session_event_sender
        if (
            sender is not None or self._has_eligible_hooks(self._cost_callbacks)
        ) and self.session_active(conversation, owner_id):
            if sender is not None and sender.remote_ready(conversation.project_id):
                if not math.isfinite(delta_usd):
                    return
                try:
                    micros = round(delta_usd * 1_000_000)
                except OverflowError:
                    return
                assert conversation.project_id is not None
                sender.enqueue(
                    conversation.project_id,
                    CostEvent(
                        session_id=conversation.id,
                        root_session_id=conversation.root_conversation_id,
                        owner_id=owner_id,
                        owner_generation=account_generation(owner_id) if owner_id else None,
                        day=datetime.now(UTC).date(),
                        micro_usd=micros,
                    ),
                )
            else:
                self._run_hooks(
                    self._cost_callbacks, SessionCostDelta(conversation, owner_id, delta_usd)
                )

    def capture_turn_end(
        self,
        session_id: str,
        owner_id: str | None,
        store: ConversationStore,
        *,
        before_position: int | None,
        last_item_id: str | None,
        capture_current: bool = False,
    ) -> Conversation | None:
        """Retain an observed boundary, or capture it while handling the terminal event."""
        if (
            self._session_event_sender is None
            and not self._has_eligible_hooks(self._turn_callbacks)
        ) or not self.may_be_enabled():
            return None
        with account_authority_scope(owner_id, account_generation(owner_id) if owner_id else None):
            if last_item_id is not None:
                before_position = store.transcript_boundary_after_item(session_id, last_item_id)
            if before_position is None and not capture_current:
                return None
            conversation = store.get_conversation(session_id)
            if conversation is None or before_position is None:
                return conversation
            return replace(conversation, next_position=before_position)

    def stored_turn_end(
        self,
        conversation: Conversation,
        owner_id: str | None,
        status: str,
        store: ConversationStore,
    ) -> None:
        """Resolve the current owner while retaining the captured transcript boundary."""
        if (
            (
                self._session_event_sender is None
                and not self._has_eligible_hooks(self._turn_callbacks)
            )
            or not self.may_be_enabled()
            or conversation.project_id is None
        ):
            return
        with account_authority_scope(owner_id, account_generation(owner_id) if owner_id else None):
            owner = store.get_session_owner_authority(
                conversation.root_conversation_id, owner_only=True
            )
        # Recheck the canonical owner in case the session has changed ownership.
        with account_authority_scope(
            owner.user_id if owner else None, owner.generation if owner else None
        ):
            self.turn_end(conversation, owner.user_id if owner else None, status)

    def token_usage(self, conversation: Conversation, tokens: TurnTokens) -> None:
        """:class:`~omnigent.server.session_hooks.SessionHooks`: log a Factory turn's tokens."""
        # The cached project gate: at most one project read per BETA_GATE_TTL_SECONDS.
        scope_id = parse_id(conversation.project_id) if conversation.project_id else None
        if scope_id is None or not self.may_be_enabled() or not self.beta_open(scope_id):
            return
        _logger.info(
            "factory turn token usage",
            extra=debug_event(
                "factory_token_usage",
                session_id=conversation.id,
                project_id=conversation.project_id,
                root_session_id=conversation.root_conversation_id,
                identity_id=identity_key(
                    (conversation.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY)
                ),
                model=tokens.model,
                input_tokens=tokens.input_tokens,
                output_tokens=tokens.output_tokens,
                cache_read_input_tokens=tokens.cache_read_input_tokens,
                cache_creation_input_tokens=tokens.cache_creation_input_tokens,
            ),
        )

    def turn_end(self, conversation: Conversation, owner_id: str | None, status: str) -> None:
        """Check the project gate under the event owner's authority on the hook worker."""
        with account_authority_scope(owner_id, account_generation(owner_id) if owner_id else None):
            if (
                (
                    self._session_event_sender is not None
                    or self._has_eligible_hooks(self._turn_callbacks)
                )
                and self.may_be_enabled()
                and self.session_active(conversation, owner_id)
            ):
                sender = self._session_event_sender
                if sender is not None and sender.remote_ready(conversation.project_id):
                    assert conversation.project_id is not None
                    sender.enqueue(
                        conversation.project_id,
                        TurnEndedEvent(
                            session_id=conversation.id,
                            owner_id=owner_id,
                            owner_generation=account_generation(owner_id) if owner_id else None,
                            status=status,
                            at=int(time.time()),
                            boundary=conversation.next_position,
                            session_created_at=conversation.created_at,
                        ),
                    )
                else:
                    self._run_hooks(
                        self._turn_callbacks, SessionTurnEnd(conversation, owner_id, status)
                    )

    def on_ticket_events(
        self, listener: Callable[[TicketActivityChange], None]
    ) -> Callable[[], None]:
        """Call *listener* after each ticket write that records activity; returns a
        function that stops it. It runs on the writer's thread, so it must be quick."""
        with self._lock:
            self._ticket_listeners.append(listener)

        def remove() -> None:
            with self._lock:
                if listener in self._ticket_listeners:
                    self._ticket_listeners.remove(listener)

        return remove

    def on_ticket_activity(
        self, listener: Callable[[TicketActivityHint], None]
    ) -> Callable[[], None]:
        """Call *listener* with a hint after each committed write that can move a ticket's
        activity, including writes no ticket listener sees; returns a function that stops
        it. It runs on the writer's thread, so it must be quick."""
        with self._lock:
            self._activity_listeners.append(listener)

        def remove() -> None:
            with self._lock:
                if listener in self._activity_listeners:
                    self._activity_listeners.remove(listener)

        return remove

    def watch_ticket_activity(
        self,
        listener: Callable[[TicketActivityHint], None],
        projects: Iterable[tuple[int, str]],
    ) -> None:
        """Call *listener* only for hints on these (workspace, project) keys, replacing its
        earlier keys; no keys stops it. Unlike :meth:`on_ticket_activity`, a hint reaches
        only the listeners indexed under its own project, so one hint costs its project's
        watchers, not every listener."""
        keys = frozenset(projects)
        with self._lock:
            old = self._activity_projects_of.pop(listener, frozenset())
            for key in old - keys:
                members = self._activity_by_project.get(key)
                if members is not None:
                    members.pop(listener, None)
                    if not members:
                        del self._activity_by_project[key]
            for key in keys - old:
                self._activity_by_project.setdefault(key, {})[listener] = None
            if keys:
                self._activity_projects_of[listener] = keys

    def forward_ticket_activity(self, forwarder: TicketActivityForwarder) -> Callable[[], None]:
        """Send each local activity hint through *forwarder*; remote hints never are.
        Returns the function that stops forwarding and closes the forwarder."""
        remove_listener = self.on_ticket_activity(forwarder.offer)

        def stop() -> None:
            remove_listener()
            forwarder.close()

        return stop

    def ticket_activity_hinted(
        self, project_id: str, ticket_ids: Iterable[str] | None = None
    ) -> None:
        """Tell activity listeners *ticket_ids* (or every ticket of the project) may have
        moved, after the write commits. Runs no query."""
        ids = None if ticket_ids is None else frozenset(ticket_ids)
        if ids is not None and not ids:
            return
        _tell_activity(self, TicketActivityHint(current_workspace_id(), project_id, ids))

    def on_settings_changed(self, listener: Callable[[SettingsHint], None]) -> Callable[[], None]:
        """Call *listener* with a hint after each committed settings write on this server.

        It runs on the writer's thread, so it must be quick. Writes on other servers are
        not reported; the board's timed re-read covers them only while no Home space is
        linked, and otherwise they show on its next settings read.
        """
        with self._lock:
            self._settings_listeners.append(listener)

        def remove() -> None:
            with self._lock:
                if listener in self._settings_listeners:
                    self._settings_listeners.remove(listener)

        return remove

    def settings_hinted(self, project_id: str) -> None:
        """Tell settings listeners *project_id*'s settings were written. Runs no query."""
        _tell_settings(self, SettingsHint(current_workspace_id(), project_id))

    def ticket_activity_received(
        self, workspace_id: int, project_id: str, ticket_ids: Iterable[str] | None = None
    ) -> None:
        """Tell activity listeners about a hint another server sent, marked ``remote``.

        For a deployment whose ticket writes are served on more than one server: it
        forwards each local hint (see :meth:`on_ticket_activity`) to the server holding
        the project's open sockets, which calls this. Runs no query.
        """
        ids = None if ticket_ids is None else frozenset(ticket_ids)
        if ids is not None and not ids:
            return
        _tell_activity(self, TicketActivityHint(workspace_id, project_id, ids, remote=True))

    def ticket_events_written(
        self, ticket: Ticket | TicketEvent, events: Sequence[TicketEvent] = ()
    ) -> None:
        """Tell the listeners a ticket write recorded activity, and its *events*. Runs no query."""
        change = TicketActivityChange(
            current_workspace_id(),
            ticket.project_id,
            ticket.ticket_id if isinstance(ticket, TicketEvent) else ticket.id,
            ticket.position if isinstance(ticket, TicketEvent) else ticket.next_event_position - 1,
            tuple(events),
        )
        collected = _TICKET_WRITE_CHANGES.get()
        if collected is not None and change.events:
            collected.append(change)
        with self._lock:
            listeners = tuple(self._ticket_listeners)
        for listener in listeners:
            try:
                listener(change)
            except Exception:
                _logger.exception("A Factory ticket listener failed")
        _tell_activity(
            self,
            TicketActivityHint(
                change.workspace_id, change.project_id, frozenset((change.ticket_id,))
            ),
        )

    def ticket_events_pushed(self, event: TicketEvent, events: Sequence[TicketEvent]) -> None:
        """Hand a ticket write's *events* to the write's push only.

        Unlike :meth:`ticket_events_written`, no ticket listener is told and no automation
        occurrence is recorded; outside a collecting write this does nothing.
        """
        collected = _TICKET_WRITE_CHANGES.get()
        if collected is None or not events:
            return
        collected.append(
            TicketActivityChange(
                current_workspace_id(),
                event.project_id,
                event.ticket_id,
                event.position,
                tuple(events),
                push_only=True,
            )
        )

    @staticmethod
    def _has_eligible_hooks(callbacks: list[_SessionCallback[_EventT]]) -> bool:
        return any(registration.is_eligible() for registration in tuple(callbacks))

    @staticmethod
    def _run_hooks(callbacks: list[_SessionCallback[_EventT]], event: _EventT) -> None:
        for registration in tuple(callbacks):
            try:
                if registration.is_eligible():
                    registration.callback(event)
            except Exception:
                _logger.exception("A Factory session hook failed")

    def live_router_session(
        self,
        project: Project,
        *,
        conversation: Conversation | None = None,
        label_keys: tuple[str, ...] = LIVE_IDENTITY_LABEL_KEYS,
        identities: dict[str, ProjectIdentity | None] | None = None,
        expected_session_id: str | None = None,
    ) -> Conversation | None:
        """Resolve manager placement through keyed identity/session reads, without writes.

        A *conversation* already read, with :data:`LIVE_IDENTITY_LABEL_KEYS`, stands in for
        the router's session read when it's that session.
        """
        cached = identities if identities is not None else {}

        def identity(identity_id: str) -> ProjectIdentity | None:
            if identity_id not in cached:
                cached[identity_id] = self.identities.get_identity(project.id, identity_id)
            return cached[identity_id]

        lead = identity(LEAD_IDENTITY_UUID)
        if lead is None:
            return None
        settings = factory_settings(project.config)
        retired = retired_identities(settings)
        selected = settings.get(ROUTER_SETTING)
        router = lead
        if isinstance(selected, str) and selected != lead.id and selected not in retired:
            found = identity(selected)
            if found is not None:
                router = found
        if router.id in retired:
            return None
        if expected_session_id is not None and router.active_session_id != expected_session_id:
            return None
        known = (
            conversation if conversation and conversation.id == router.active_session_id else None
        )
        return self.read_live_identity_session(
            project, router, conversation=known, label_keys=label_keys
        )

    def read_live_identity_session(
        self,
        project: Project,
        identity: ProjectIdentity,
        *,
        conversation: Conversation | None = None,
        label_keys: tuple[str, ...] = LIVE_IDENTITY_LABEL_KEYS,
    ) -> Conversation | None:
        """Read a live role binding without repairing labels or archiving stalled starts."""
        session = self._active_identity_session(identity, conversation, label_keys)
        return (
            session
            if session and _live_for(project.id, identity.id, session, now_epoch())
            else None
        )

    def _active_identity_session(
        self,
        identity: ProjectIdentity,
        conversation: Conversation | None,
        label_keys: tuple[str, ...] = LIVE_IDENTITY_LABEL_KEYS,
    ) -> Conversation | None:
        if identity.active_session_id is None or self._sessions is None:
            return None
        session = conversation or self._sessions.get_conversation(
            identity.active_session_id, label_keys=label_keys
        )
        return session if session and session.id == identity.active_session_id else None

    def live_identity_session(
        self,
        project: Project,
        identity: ProjectIdentity,
        *,
        read_only: bool = False,
        conversation: Conversation | None = None,
    ) -> Conversation | None:
        """The identity's active session while it still works as the identity: not
        deleted, archived or closed, and still in the project under its label.

        A supplied conversation must include at least :data:`LIVE_IDENTITY_LABEL_KEYS`.
        Otherwise, read only those labels; other labels need a separate read.
        """
        if read_only:
            return self.read_live_identity_session(project, identity, conversation=conversation)
        session = self._active_identity_session(identity, conversation)
        if session is None or self._sessions is None:
            return None
        pending = session.labels.get(PROJECT_IDENTITY_PENDING_LABEL_KEY)
        if _session_ended(project.id, identity.id, session):
            if pending == "1" and not self._sessions.replace_label_if(
                session.id, PROJECT_IDENTITY_PENDING_LABEL_KEY, expected="1", value="abandoned"
            ):
                raise OmnigentError(
                    "The identity start changed; retry using its current session",
                    code=ErrorCode.CONFLICT,
                )
            return None
        if _start_lapsed(session, now_epoch()):
            if pending == "abandoned" or self._sessions.replace_label_if(
                session.id, PROJECT_IDENTITY_PENDING_LABEL_KEY, expected="1", value="abandoned"
            ):
                self._sessions.update_conversation(session.id, archived=True)
                return None
        return session

    def project_session(
        self,
        project: Project,
        session_id: str | None,
        *,
        label_keys: tuple[str, ...] | None = None,
    ) -> Conversation | None:
        """*session_id* when it may receive *project*'s ticket deliveries: an open session
        filed in the project and owned by the project's owner. Otherwise ``None``, and a
        session outside the project or its owner's sessions is logged."""
        if session_id is None or self._sessions is None:
            return None
        if label_keys is None:
            session = self.session_conversation(session_id)
        else:
            session = self.session_conversation(
                session_id, label_keys=tuple(sorted({CLOSED_LABEL_KEY, *label_keys}))
            )
        return self.eligible_project_session(project, session)

    def eligible_project_session(
        self, project: Project, session: Conversation | None
    ) -> Conversation | None:
        """Check a loaded destination whose labels include the closed-session marker."""
        if (
            session is None
            or session.archived
            or is_session_closed(session.labels, session.title, conversation_id=session.id)
        ):
            return None
        owner = self.owner_of_session(session) if self._session_owner is not None else None
        if parse_id(session.project_id) != parse_id(project.id) or (
            self._session_owner is not None and owner != project.user_id
        ):
            _logger.warning(
                "Not delivering project %s ticket activity to session %s, which is outside "
                "the project or its owner's sessions",
                project.id,
                session.id,
            )
            return None
        return session

    def notification_input_saved(
        self, project: Project, session_id: str | Conversation | None, input_id: str
    ) -> bool:
        """Check saved evidence, reusing a loaded destination or fetching its identity only."""
        if self._sessions is None:
            return False
        session = (
            self._sessions.get_conversation(session_id, label_keys=())
            if isinstance(session_id, str)
            else session_id
        )
        if session is None or parse_id(session.project_id) != parse_id(project.id):
            return False
        if self._session_owner is not None and self._session_owner(session) != project.user_id:
            return False
        return self._sessions.get_item(
            session.id, input_id
        ) is not None or self._sessions.factory_delivery_saved(session.id, input_id)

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
            if (
                session is None
                or session.archived
                or is_session_closed(session.labels, session.title, conversation_id=session.id)
            ):
                break
            if PROJECT_IDENTITY_PENDING_LABEL_KEY not in session.labels:
                # A delete committed between the row and label reads leaves the row without
                # labels, so a missing pending label is trusted only once a re-read agrees.
                session = await asyncio.to_thread(self._sessions.get_conversation, session_id)
                if (
                    session is None
                    or session.archived
                    or is_session_closed(session.labels, session.title, conversation_id=session.id)
                ):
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

    def require_coordination(
        self,
        source_session_id: str | None,
        action: str,
        *,
        label_keys: tuple[str, ...] | None = None,
        conversation: Conversation | None = None,
    ) -> None:
        """Keep role side chats and their descendants limited to reads and comments.

        Unreadable creator provenance denies coordination, including after deletion.
        A projected conversation must include coordination and owner-lookup labels.
        Extra owner-lookup keys can be passed in label_keys; None keeps full reads.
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
                sessions[session_id] = (
                    self.session_conversation(session_id)
                    if label_keys is None
                    else self.session_conversation(
                        session_id,
                        label_keys=tuple(sorted({*COORDINATION_LABEL_KEYS, *label_keys})),
                    )
                )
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
                    or self.owner_of_session(creator) != self.owner_of_session(current)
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

        source = conversation or load(source_session_id)
        if source is not None:
            if source.id != source_session_id:
                raise unavailable()
            sessions[source.id] = source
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
        request_fields: Mapping[str, Any] | None = None,
        source_session_id: str | None = None,
        from_agent: bool = False,
        managed: bool = False,
        identity: ProjectIdentity | None = None,
        check_live: bool = True,
    ) -> IdentityStart:
        """Resolve role settings and check the selected agent's approval policy."""
        if not self.project_active(project):
            raise OmnigentError(
                "This project hasn't turned Factory on", code=ErrorCode.INVALID_INPUT
            )
        identity = identity or self.identities.get_identity(project.id, identity_id)
        start, agent = self.identity_session_settings(
            project,
            identity_id,
            explicit=explicit,
            request_fields=request_fields,
            source_session_id=source_session_id,
            from_agent=from_agent,
            managed=managed,
            identity=identity,
            check_live=check_live,
            project_checked=True,
            validate_own_agent=True,
        )
        if agent is not None:
            require_agent_keeps_approval(self, agent, identity.name if identity else "This role")
        return start

    def identity_session_settings(
        self,
        project: Project,
        identity_id: str,
        *,
        explicit: Collection[str],
        request_fields: Mapping[str, Any] | None = None,
        source_session_id: str | None = None,
        from_agent: bool = False,
        managed: bool = False,
        identity: ProjectIdentity | None = None,
        check_live: bool = True,
        project_checked: bool = False,
        validate_own_agent: bool = False,
        prepared: IdentityStart | None = None,
    ) -> tuple[IdentityStart, Agent | None]:
        """Read agent rows and merge launch fields using cached specs outside preflight.

        The caller has already loaded *project* as its owner. An ``agent_id`` the
        project's identities may not run is ignored, so the project's agent applies.
        Nobody starts an identity that has a live session, and an agent starts one only
        through the identity's start route, which sets nothing but the identity. The
        session's agent, the identity's or else the project's, must keep approval.

        :param explicit: The create fields the request sets; the identity's overrides
            apply to the rest.
        :param request_fields: Explicit launch values used to check inherited model compatibility.
        :param source_session_id: The verified agent session the start route passes
            for the agent that called it.
        :param from_agent: Whether a runner sent the request, verified or not.
        :param managed: Whether the session gets a new managed host rather than a
            connected one, so it takes none of the project's placement.
        :param identity: A snapshot already read under the role's row lock.
        :param check_live: Whether to reject a live binding here. The role claim
            checks it while holding its own lock.
        :param validate_own_agent: Run the start's approval check before merging an own
            agent's launch defaults. Locked revalidation uses only the warmed cache.
        :param prepared: Reuse project metadata from earlier unlocked preparation.
        :raises OmnigentError: ``INVALID_INPUT`` when the project hasn't turned Factory
            on, the identity is retired, or the overrides can't apply;
            ``FORBIDDEN`` for a start the
            caller may not make; :class:`IdentitySessionLive` (``CONFLICT``) when the
            identity is already working; ``NOT_FOUND`` without the identity.
        """
        if not project_checked and not self.project_active(project):
            raise OmnigentError(
                "This project hasn't turned Factory on", code=ErrorCode.INVALID_INPUT
            )
        identity = identity or self.identities.get_identity(project.id, identity_id)
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        self.check_identity_start(
            project, identity, source_session_id=source_session_id, from_agent=from_agent
        )
        # Whoever asks, the owner in person too: session create never replaces a live one.
        if check_live and (live := self.live_identity_session(project, identity)) is not None:
            raise IdentitySessionLive(identity.name, live.id)
        if self.agent_store is None:
            raise OmnigentError(
                "This server can't check the agents identities run", code=ErrorCode.INVALID_INPUT
            )
        from omnigent.factory.identities import (
            _RoleAgents,
            agent_is_role_copy,
            identity_launch_settings,
        )
        from omnigent.factory.role_agents import native_role_copy_source

        role_agents = _RoleAgents(self, project, None)
        if prepared is not None and validate_own_agent:
            # Copy claims reuse the source; locked validation rereads the launch agent.
            role_agents.agents.update(prepared.project_agents)
        configured = project.config.get("agent_id")
        configured = parse_id(configured) if isinstance(configured, str) else None
        agent = None
        if "agent_id" not in explicit:
            agent = resolved_agent(self, project, identity.agent_id)
            if agent is not None:
                role_agents.agents[agent.id] = agent
            if configured is not None and (
                agent is None
                or native_role_copy_source(project, identity.id, identity.agent_id) is not None
            ):
                default = role_agents.get(configured)
                if agent is None or (
                    default is not None and usable_by_identities(default, project)
                ):
                    agent = default
        if (
            validate_own_agent
            and agent is not None
            and identity.agent_id is not None
            and not agent_is_role_copy(project, identity)
        ):
            require_agent_keeps_approval(self, agent, identity.name)
        if prepared is not None:
            project_agent_harness = prepared.project_agent_harness
        else:
            project_agent_harness = role_agents.project_harness(memory_only=not validate_own_agent)
        spec = role_agents.specs.get(agent.id) if agent is not None else None
        if spec is None and agent is not None:
            if validate_own_agent:
                try:
                    spec = role_agents.spec(agent, quiet=True)
                except OmnigentError:
                    # An unreadable bundle keeps the name-based harness.
                    spec = None
            elif self.agent_cache is not None:
                spec = self.agent_cache.peek_spec(agent.id, agent.bundle_location)
        project_agents = (
            {configured: role_agents.agents[configured]}
            if configured is not None and configured in role_agents.agents
            else {}
        )
        launch_settings = identity_launch_settings(
            project,
            identity,
            managed=managed,
            agent=agent,
            spec=spec,
            project_agent_harness=project_agent_harness,
            request_fields=request_fields,
        )
        fields = identity_create_fields(launch_settings, explicit=explicit)
        fields["labels"] = identity_launch_labels(launch_settings)
        from omnigent.factory.role_launch import ROLE_PERMISSION_CONFIG_LABEL_KEY

        fields["labels"][ROLE_PERMISSION_CONFIG_LABEL_KEY] = json.dumps(
            {"configured_mode": launch_settings.get("permission_mode")}
        )
        if agent is not None and identity.agent_id == agent.id:
            fields["agent_id"] = agent.id
        return IdentityStart(
            identity.id, fields, identity.active_session_id, project_agent_harness, project_agents
        ), agent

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
        reads = _SESSION_READS.get()
        known = (
            {
                key: reads.active_projects[(current_workspace_id(), key)]
                for key in wanted
                if (current_workspace_id(), key) in reads.active_projects
            }
            if reads is not None and reads.runtime is self
            else {}
        )
        for key in known:
            wanted.pop(key)
        from omnigent.server.session_sharing import session_policy_projects

        # Within one access check, reuse the policy's row; project_active reads the flag live.
        projects.update(session_policy_projects(self._project_store, list(wanted)))
        return {
            **known,
            **{key: project for key, project in projects.items() if self.project_active(project)},
        }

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
        projects = self._session_projects(user_id, sessions)
        if not projects or user_id is None:
            return {}
        owners = _PARENT_PROJECT_OWNERS.get()
        if owners is not None:
            owners.update((project.id, project.user_id) for project in projects.values())
        levels: dict[str, int] = {}
        sessions_by_id = {session.id: session for session in sessions}
        for chunk in batched(projects, MAX_LEVELS_BATCH):
            answer = self._access_provider.session_levels(
                user_id,
                chunk,
                sessions={session_id: sessions_by_id[session_id] for session_id in chunk},
            )
            levels.update(
                (session_id, answer[session_id])
                for session_id in chunk
                if answer.get(session_id) in _SESSION_LEVELS
            )
        return levels

    def session_input_project(self, user_id: str, session: Conversation) -> Project | None:
        """The active project whose shares can add input to this top-level session."""
        return self._session_projects(user_id, [session]).get(session.id)

    def shares_input(self, user_id: str, session: Conversation) -> bool:
        """Whether *session*'s Factory project lets anyone but *user_id* add input to it."""
        project = self.session_input_project(user_id, session)
        if project is None:
            return False
        if project.user_id != user_id:
            return True
        return self.project_has_other_editors(project)

    def project_has_other_editors(self, project: Project) -> bool:
        """Whether anyone but the owner of *project* holds Edit or Manage on it.

        Reads at most ``SHARES_INPUT_MAX_PAGES`` grant pages, ``MAX_LEVELS_BATCH`` each.
        """
        after: str | None = None
        for _ in range(SHARES_INPUT_MAX_PAGES):
            page = self._access_provider.grants(project, after=after, limit=MAX_LEVELS_BATCH)
            if any(
                grant.user_id != project.user_id and grant.level in (LEVEL_EDIT, LEVEL_MANAGE)
                for grant in page.items
            ):
                return True
            if page.next_cursor is None:
                return False
            if page.next_cursor == after:
                return True
            after = page.next_cursor
        # An incomplete scan counts as shared input, so agent writes stay restricted.
        return True

    def project_grants(self, project: Project, *, after: str | None, limit: int) -> Page[Grant]:
        """One page of stored shares through the deployment's sharing policy."""
        try:
            return self._access_provider.grants(project, after=after, limit=limit)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

    def grant_project(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        """Grant access through the deployment's sharing policy."""
        self._access_provider.grant(project, user_id, level, actor=actor)
        # A changed level can narrow what an open panel may read.
        self.ticket_activity_hinted(project.id)

    def revoke_project(self, project: Project, user_id: str, *, actor: str) -> None:
        """Revoke access through the deployment's sharing policy."""
        self._access_provider.revoke(project, user_id, actor=actor)
        self.ticket_activity_hinted(project.id)

    def project_level(
        self,
        project: Project,
        user_id: str | None,
        *,
        session: Session | None = None,
        known_active: bool = False,
    ) -> int | None:
        """*user_id*'s level on *project*: MANAGE for its owner, else what its shares give.

        The provider is asked only for a user sharing applies to (see
        :meth:`shared_projects`); everyone else gets ``None``. With *session*,
        providers supporting transactional reads reuse the locked write connection.
        Set *known_active* only after checking this project's activity in the same read.
        """
        if project.user_id == user_id:
            return LEVEL_MANAGE
        if not self._sharing_on_for(user_id):
            return None
        provider = self._access_provider
        transactional = getattr(provider, "level_in_transaction", None)
        if session is not None and transactional is not None:
            level = transactional(project, user_id, session=session)
        elif session is None and known_active:
            reader = getattr(provider, "level_for_active_project", provider.level)
            level = reader(project, user_id)
        else:
            level = provider.level(project, user_id)
        return level if level in GRANTABLE_LEVELS else None

    def project_cleanup_level(self, project: Project, user_id: str | None) -> int | None:
        """Stored access for cleanup, independent of Factory flags and encrypted roles."""
        if project.user_id == user_id:
            return LEVEL_MANAGE
        if user_id is None or FACTORY_CONFIG_KEY not in project.config:
            return None
        reader = getattr(self._access_provider, "cleanup_level", self._access_provider.level)
        level = reader(project, user_id)
        return level if level in GRANTABLE_LEVELS else None

    def project_members(self, project: Project, *, limit: int) -> dict[str, int]:
        """The people who can see *project*: its owner, at MANAGE, and up to *limit* grantees.

        Each maps to their level, regardless of their personal rollout flag.
        Reads at most ``ceil(limit / SHARED_PROJECT_PAGE)`` pages of grants.
        """
        return self.project_members_with_completeness(project, limit=limit)[0]

    def project_members_with_completeness(
        self, project: Project, *, limit: int
    ) -> tuple[dict[str, int], bool]:
        """Bounded project members and whether the final grant page was reached."""
        members: dict[str, int] = {}
        if project.user_id is not None:
            members[project.user_id] = LEVEL_MANAGE
        after: str | None = None
        read = 0
        while read < limit:
            page = self._access_provider.grants(
                project, after=after, limit=min(SHARED_PROJECT_PAGE, limit - read)
            )
            read += len(page.items) or limit
            members.update(
                (grant.user_id, grant.level)
                for grant in page.items
                if grant.level in GRANTABLE_LEVELS and grant.user_id != project.user_id
            )
            if (after := page.next_cursor) is None:
                break
        return members, after is None

    def visible_projects(
        self, user_id: str | None, project_ids: Sequence[str]
    ) -> dict[str, tuple[Project, int]]:
        """The Factory projects among the first ``MAX_LEVELS_BATCH`` of *project_ids*
        that *user_id* can see, with its level: its own at MANAGE, and those shared with it.

        Reads the projects by primary key and asks the provider once for the rest.
        """
        wanted = list(dict.fromkeys(p for value in project_ids if (p := parse_id(value))))
        wanted = wanted[:MAX_LEVELS_BATCH]
        if self._project_store is not None:
            projects = self._active_projects(wanted)
        else:
            read = {project_id: self.project(project_id) for project_id in wanted}
            projects = {
                key: project
                for key, project in read.items()
                if project is not None and self.project_active(project)
            }
        visible = {
            key: (project, LEVEL_MANAGE)
            for key, project in projects.items()
            if project.user_id == user_id
        }
        others = [project for key, project in projects.items() if key not in visible]
        if others and self._sharing_on_for(user_id):
            levels = self._access_provider.levels([project.id for project in others], user_id)
            visible.update(
                (project.id, (project, levels[project.id]))
                for project in others
                if levels.get(project.id) in GRANTABLE_LEVELS
            )
        return visible

    def session_identity(
        self,
        session_id: str,
        project_id: str,
        *,
        session: Session | None = None,
        lock: bool = False,
        conversation: Conversation | None = None,
    ) -> str | None:
        """The identity *session_id* works as in project *project_id*, or ``None``.

        Reads the session by primary key, with its labels, unless the caller passes the
        *conversation* it already loaded. With *session*, the identity binding is read on
        the caller's transaction and may be locked through commit.
        """
        if self._sessions is None:
            return None
        if conversation is None or conversation.id != session_id:
            conversation = self.session_conversation(session_id)
        if conversation is None or parse_id(conversation.project_id) != parse_id(project_id):
            return None
        identity_id = identity_key(conversation.labels.get(PROJECT_IDENTITY_LABEL_KEY))
        if (
            identity_id is None
            or conversation.archived
            or is_session_closed(
                conversation.labels, conversation.title, conversation_id=conversation.id
            )
        ):
            return None
        identity = self.identities.get_identity(
            project_id, identity_id, session=session, lock=lock
        )
        return (
            identity_id
            if identity is not None and identity.active_session_id == session_id
            else None
        )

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

    def project(self, project_id: str, *, refresh_gate: bool = True) -> Project | None:
        """The project with *project_id* in the current workspace, whoever owns it.

        For server-side hooks that start from a session rather than an owner. Runs one
        primary-key query. Cleanup passes ``refresh_gate=False`` to avoid decoding
        the Lead while its key service may be unavailable.
        """
        reader = self._store("projects", lambda: _ProjectReader(self._storage_location))
        project = reader.get(project_id)
        if refresh_gate:
            self.refresh_project_gate(project_id, project)
        return project

    def projects(self, project_ids: Iterable[str]) -> dict[str, Project]:
        """Read distinct projects for any owner in one query."""
        reader = self._store("projects", lambda: _ProjectReader(self._storage_location))
        return reader.get_many(project_ids)

    @property
    def settings(self) -> SqlAlchemyFactorySettingsStore:
        return self._store(
            "settings",
            lambda: SqlAlchemyFactorySettingsStore(
                self._storage_location,
                session_ids=self._session_ids(),
                uses_sql_sharing=self.uses_sql_sharing,
                on_committed=self.settings_hinted,
            ),
        )

    @property
    def file_lifecycle(self) -> FactoryFileLifecycle:
        from omnigent.factory.file_lifecycle import FactoryFileLifecycle

        return self._store(
            "file_lifecycle", lambda: FactoryFileLifecycle(self.file_store, self._storage_location)
        )

    @property
    def tickets(self) -> SqlAlchemyProjectTicketStore:
        return self._store(
            "tickets",
            lambda: SqlAlchemyProjectTicketStore(
                self._storage_location,
                session_ids=self._session_ids(),
                ticket_numbers_ready=self._ticket_numbers_ready,
            ),
        )

    @property
    def seen(self) -> SqlAlchemyFactorySeenStore:
        """People's read markers and Inbox entries, one ``preferences`` row per board."""
        return self._store("seen", lambda: SqlAlchemyFactorySeenStore(self._storage_location))

    @property
    def identities(self) -> SqlAlchemyProjectIdentityStore:
        return self._store(
            "identities",
            lambda: SqlAlchemyProjectIdentityStore(
                self._storage_location, session_ids=self._session_ids()
            ),
        )

    @property
    def beta(self) -> SqlAlchemyBetaFactoryStore:
        """The beta store, opened on first use, behind :meth:`beta_open`."""

        def build() -> SqlAlchemyBetaFactoryStore:
            from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

            return SqlAlchemyBetaFactoryStore(
                self._storage_location,
                gate=self.beta_open,
            )

        return self._store("beta", build)

    def validate_ticket_labels(self, project: Project, labels: Sequence[dict[str, str]]) -> None:
        """Validate optional thread links at the shared ticket-write boundary."""
        if (
            not any(label["key"] == "slack-thread" for label in labels)
            or not self.may_be_enabled()
            or not self.enabled_for(project.user_id)
            or not self.beta_ready()
        ):
            return
        from omnigent.factory.beta.slack_threads import THREAD_LABEL, resolve_thread

        for label in labels:
            if label["key"] == THREAD_LABEL:
                resolve_thread(self, project, label["value"])

    def mount_beta(self, app: FastAPI, *, auth_provider: AuthProvider | None) -> None:
        """Mount the beta features' routes and serve their tools. Runs no query.

        Every route answers 404 while the gate is closed. The tools are served through
        one provider, registered only when some feature has a tool.
        """
        from omnigent.factory.beta import routes, tools

        routes.mount(app, auth_provider)
        if tools.TOOLS:
            self.register_tool_provider(tools.BetaToolProvider(self))

    @property
    def project_loop_restarts(self) -> int:
        """Count of project pushes that found the gate open; retiring loops compare it."""
        return self._project_loop_restarts

    def request_project_loop_restart(self) -> None:
        """Mark that a project push saw the gate open; a loop that read closed keeps running."""
        self._project_loop_restarts += 1

    def start_beta_hooks(self) -> None:
        """Join the beta features' session callbacks once, even while Factory is off.

        Usage checks the deployment-wide background gate on each call. Every event
        still passes :meth:`beta_open` before its callbacks run.
        Starting again before :meth:`close` adds nothing. Call this from the server's
        startup, not concurrently.
        """
        from omnigent.factory.beta import hooks

        if self._stop_beta_hooks is None:
            with self._lock:
                self._cost_buffer_closed = False
            self._stop_beta_hooks = hooks.register(self)

    def prepare_project_deletion(self, project: Project) -> bool:
        """Drain files, folders and file comments while the project still
        exists so incomplete cleanup can retry."""
        if not self.tables_ready() or FACTORY_CONFIG_KEY not in project.config:
            return True
        if self.tickets.count_project_tickets(project.id, limit=1):
            return False
        if not self._delete_project_files(project.id):
            return False
        return self._delete_project_file_review(project.id)

    def detach_deleted_project_agents(self, project: Project) -> None:
        """Return a committed deletion's agents to their owner, bounded and
        best-effort — never inside the deletion's transaction.

        Runs once the project's row is gone, so a deletion that failed before
        it left its agents exactly where they were, project-scoped. One batch
        per call: whatever it leaves is an orphan the personal listing's
        recovery returns to the owner. Follows the deletion's own readiness —
        a project whose Factory tables were not ready was deleted by the base
        path, which did no Factory work — and the detach gates itself on top:
        schema, and the owner's live Factory flag, so this spends nothing a
        server with Factory off wouldn't. A failure is logged, never raised,
        for the project is already deleted.
        """
        if self.agent_store is None or not self.tables_ready():
            return
        try:
            self.agent_store.detach_project_agents(
                project.id, owner=agent_owner(project), max_batches=1
            )
        except Exception:
            _logger.warning(
                "Could not return the deleted project %s's agents to their owner",
                project.id,
                exc_info=True,
            )

    def delete_project_data(
        self, project: Project, *, user_ids: Sequence[str] | None = None
    ) -> bool:
        """Remove *project*'s non-ticket Factory data only after all tickets are gone.

        It runs for any project with a Factory namespace, even after the feature
        or project opt-in is turned off, so deletion leaves no core rows behind.
        Beta documents and events are removed by retention outside this request.
        Queue storage needs deleted-project cleanup before a production consumer is enabled.
        External providers still receive their post-commit notification when
        Factory tables are unavailable; the SQL provider's callback is skipped.

        :returns: ``False`` without mutations when tickets remain, so the
            caller must keep the project row and try again; otherwise ``True``.
        """
        if FACTORY_CONFIG_KEY not in project.config:
            return True
        tables_ready = self.tables_ready()
        if tables_ready and self.tickets.count_project_tickets(project.id, limit=1):
            return False
        try:
            if tables_ready:
                self.identities.delete_project_identities(project.id)
                if self._sql_grants_ready():
                    self.seen.delete_project(
                        project.id,
                        self.project_cleanup_users(project) if user_ids is None else user_ids,
                    )
        finally:
            self.refresh_project_gate(project.id, None)
            self._notify_project_deleted(
                project, tables_ready=tables_ready and self._sql_grants_ready()
            )
        return True

    def _notify_project_deleted(self, project: Project, *, tables_ready: bool) -> None:
        """Notify external providers even when SQL cleanup is unavailable."""
        if tables_ready or not self.uses_sql_sharing():
            self._access_provider.on_project_deleted(project)

    def supports_manager_project_deletion(self) -> bool:
        """Whether provider cleanup leaves a deleting Manager's grant intact for retries."""
        from omnigent.factory.sharing_policy import SharingPolicyProvider
        from omnigent.stores.project_store.access import DefaultProjectAccessProvider

        provider = self._access_provider
        while isinstance(provider, SharingPolicyProvider):
            if (
                type(provider).cleanup_project_grants
                is not SharingPolicyProvider.cleanup_project_grants
            ):
                return False
            provider = provider.inner
        cleanup = getattr(provider, "cleanup_project_grants", None)
        return (
            cleanup is None
            or getattr(cleanup, "__func__", None)
            is DefaultProjectAccessProvider.cleanup_project_grants
        )

    def uses_sql_sharing(self) -> bool:
        """Whether membership changes participate in the project's SQL transaction."""
        from omnigent.factory.share_provider import SqlProjectShareProvider
        from omnigent.factory.sharing_policy import SharingPolicyProvider

        provider = self._access_provider
        while isinstance(provider, SharingPolicyProvider):
            provider = provider.inner
        return isinstance(provider, SqlProjectShareProvider)

    def _delete_project_files(self, project_id: str) -> bool:
        """Delete the project's files in bounded batches; ``False`` while some remain."""
        # Imported here because the files module builds on this one.
        from omnigent.factory.file_lifecycle import FactoryFileLifecycle, scope, supported
        from omnigent.factory.files import delete_project_files

        if self.artifact_store is None or not supported(self.file_store, self._storage_location):
            from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

            # A changed storage configuration must not strand older file rows.
            original = SqlAlchemyFileStore(self._storage_location)
            # Cached lifecycles or other servers may still write the original database.
            FactoryFileLifecycle(original, self._storage_location).mark_project_deleting(
                project_id
            )
            stores: list[FileStore] = [original]
            if self.file_store is not None:
                stores.append(self.file_store)
            try:
                return not any(
                    store.list(session_id=scope(project_id, state), limit=1).data
                    for store in stores
                    for state in ("active", "pending", "deleting")
                )
            except Exception as exc:  # noqa: BLE001
                _logger.warning(
                    "Project file storage verification deferred: %s", type(exc).__name__
                )
                return False
        return delete_project_files(
            self,
            project_id,
            max_batches=PROJECT_DELETE_MAX_BATCHES,
        )

    def _delete_project_file_review(self, project_id: str) -> bool:
        """Drain the project database, then configured stores, in bounded batches;
        ``False`` while folders or comments remain or cleanup fails."""
        from omnigent.factory.file_comments import delete_project_comments
        from omnigent.factory.file_folders import delete_project_folders
        from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
        from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

        try:
            # Storage may have changed since these scopes were written. Drain the
            # project database first, then any independently configured store.
            original_files = SqlAlchemyFileStore(self._storage_location)
            file_stores: list[FileStore] = [original_files]
            if self.file_store is not None and (
                not isinstance(self.file_store, SqlAlchemyFileStore)
                or self.file_store._engine is not original_files._engine
            ):
                file_stores.append(self.file_store)
            for file_store in file_stores:
                if not delete_project_folders(
                    file_store, project_id, max_batches=PROJECT_DELETE_MAX_BATCHES
                ):
                    return False

            original_comments = SqlAlchemyCommentStore(self._storage_location)
            comment_stores: list[CommentStore] = [original_comments]
            if self.comment_store is not None and (
                not isinstance(self.comment_store, SqlAlchemyCommentStore)
                or self.comment_store._engine is not original_comments._engine
            ):
                comment_stores.append(self.comment_store)
            for comment_store in comment_stores:
                if not delete_project_comments(
                    comment_store, project_id, max_batches=PROJECT_DELETE_MAX_BATCHES
                ):
                    return False
            return True
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Project file review cleanup deferred: %s", type(exc).__name__)
            return False

    def delete_ticket(self, project_id: str, ticket_id: str) -> bool:
        """Delete a ticket and its files; return whether it existed.

        Internal only: concurrent attachments are unsafe. Before wiring a route/tool,
        delete file rows and output events in the same locked ticket transaction.
        """
        from omnigent.factory.files import delete_ticket_files

        delete_ticket_files(self, project_id, ticket_id)
        deleted = self.tickets.delete_ticket(project_id, ticket_id)
        if deleted:
            self.ticket_activity_hinted(project_id, (ticket_id,))
        return deleted

    def project_cleanup_users(self, project: Project) -> list[str]:
        """The project's owner and grantees, at most ``PROJECT_DELETE_MAX_BATCHES``
        pages of grants, whose read state goes with it."""
        users = [project.user_id or RESERVED_USER_LOCAL]
        if not self.tables_ready() or not self._sql_grants_ready():
            return users
        after: str | None = None
        for _ in range(PROJECT_DELETE_MAX_BATCHES):
            page = self._access_provider.grants(project, after=after, limit=SHARED_PROJECT_PAGE)
            users += [grant.user_id for grant in page.items]
            if (after := page.next_cursor) is None:
                break
        return users

    def start_beta_retention(
        self,
        *,
        enabled: Callable[[], bool],
        owned_projects: OwnedProjects | None = None,
        interval_seconds: float = BETA_RETENTION_INTERVAL_SECONDS,
        stop_when_closed: bool = False,
        context: contextvars.Context | None = None,
    ) -> asyncio.Task[None]:
        """Start the idle retention loop even if the background gate is closed.

        Each tick checks the gate before doing work; no user or workspace scope is needed.
        """
        return asyncio.create_task(
            self.run_beta_retention(
                enabled=enabled,
                owned_projects=owned_projects,
                interval_seconds=interval_seconds,
                stop_when_closed=stop_when_closed,
            ),
            context=context,
        )

    async def run_beta_retention(
        self,
        *,
        enabled: Callable[[], bool],
        owned_projects: OwnedProjects | None = None,
        interval_seconds: float = BETA_RETENTION_INTERVAL_SECONDS,
        stop_when_closed: bool = False,
    ) -> None:
        """Every *interval_seconds*, run the beta purge and then the deleted-project sweep.

        The loop always runs, but each tick does nothing while *enabled*, the server's
        background gate, is closed. The default interval is ten minutes. With
        *stop_when_closed*, the loop instead ends at the first tick that finds the gate closed.
        Purge and claims always use global leases. Each pod with an ownership hook
        walks its own project cursor. Cancellation waits for the bounded run to
        finish and release its lease.
        """
        holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        while True:
            await asyncio.sleep(interval_seconds)
            restarts_before_read = self.project_loop_restarts
            # The project plane's gate may do I/O, so its read stays off the event loop.
            gate_open = await asyncio.to_thread(enabled) if stop_when_closed else enabled()
            if not gate_open:
                # A push during the read keeps the loop; nothing awaits before the return.
                if stop_when_closed and restarts_before_read == self.project_loop_restarts:
                    return
                continue
            filter_projects = (
                self.project_ownership.for_sweep(owned_projects)
                if owned_projects is not None
                else None
            )
            run = asyncio.ensure_future(
                asyncio.to_thread(self._retention_run, holder, filter_projects=filter_projects)
            )
            try:
                await asyncio.shield(run)
            except asyncio.CancelledError:
                await asyncio.wait([run])
                raise

    def _retention_run(self, holder: str, *, filter_projects: ProjectFilter | None = None) -> None:
        from omnigent.factory.beta.workers import run_purge, run_sweep

        try:
            run_purge(self.beta, holder=holder)
            from omnigent.factory.beta.slack_manager import stop_deleted_project_managers

            run_sweep(
                self.beta,
                holder=holder,
                filter_projects=filter_projects,
                before_delete=lambda project: stop_deleted_project_managers(self, project),
            )
        except Exception:
            _logger.exception("Factory beta retention run failed")

    def close(self) -> None:
        """Stop the background hooks and usage delivery and write buffered cost totals."""
        if self._session_event_sender is not None:
            self._session_event_sender.close()
            self._session_event_sender = None
        unregister_delete, self._unregister_delete = self._unregister_delete, None
        if unregister_delete is not None:
            unregister_delete()
        stop_beta, self._stop_beta_hooks = self._stop_beta_hooks, None
        if stop_beta is not None:
            stop_beta()
        with self._lock:
            self._cost_buffer_closed = True
            unregister, self._unregister_hooks = self._unregister_hooks, None
            cost_buffer = self._stores.pop("cost_buffer", None)
            usage_delivery = self._stores.pop("usage_delivery", None)
        if unregister is not None:
            unregister()
        if usage_delivery is not None:
            usage_delivery.close()
        # Flush buffered costs after the hook workers have stopped.
        if cost_buffer is not None:
            cost_buffer.close()
        self.slack_manager_executor.close()
        beta = self._stores.get("beta")
        if beta is not None:
            beta.close()
