"""Starting or resuming the session an identity, the Lead included, works in.

An identity's sessions run with the project owner's credentials. The owner starts
any identity's session in person; Managers may also start the Lead in person. The
owner's verified agent sessions in the project start any but the Lead's. Each start
goes through the server's own session create
with the identity named, so it gets the identity's overrides, label and
active-session binding, and the usual create-time checks, and takes no creator's
placement or mode. No identity's session starts with an agent or sub-agent whose spec
skips approval, nor with launch args or a mode that skips it. Session create never
replaces a live identity session; this route resumes it.
"""

# No ``from __future__ import annotations``: FastAPI must see the route's dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
import logging
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request

from omnigent.db.account_authority import current_account_user, target_account_scope
from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Agent, Conversation
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.agent_rules import require_agent_keeps_approval, usable_by_identities
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    ProjectIdentity,
    api_identity_id,
    identity_key,
)
from omnigent.factory.module import gate
from omnigent.factory.project_settings import auto_start_roles, factory_settings
from omnigent.factory.runtime import FactoryRuntime, IdentityStart
from omnigent.factory.session_overlay import identity_start_key, with_project_defaults
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
from omnigent.planes.api import (
    RoleSessionAuthority,
    RoleSessionReply,
    RoleSessionRequest,
    RoleSessions,
)
from omnigent.planes.http_client import HttpRoleSessions, _record_kept_role_session
from omnigent.server.auth import LEVEL_MANAGE, RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
)
from omnigent.telemetry.surface import resolve_session_surface
from omnigent.tools.browser_agent_tools import (
    BROWSER_AGENT_TOOLS_LABEL,
    browser_agent_tools_creation_labels,
)
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    RUNNER_CRASH_SEAL_LABEL_KEY,
    is_session_closed,
)

_logger = logging.getLogger(__name__)

_ID_MAX_CHARS = 64
_ROLE_START_WAIT = 40.0
ROLE_LIFECYCLE_LABEL_KEYS = (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    ARCHIVED_AT_LABEL_KEY,
    CLOSED_LABEL_KEY,
    "omnigent.last_task_error_code",
    "omnigent.last_task_error_runner_id",
    "omnigent.last_task_error_host_id",
    RUNNER_CRASH_SEAL_LABEL_KEY,
)


def _agent_launch_settings(agent: Agent | None) -> tuple[object, ...] | None:
    """Compare launch configuration and authority without the derived session pointer."""
    return (
        (
            agent.id,
            agent.name,
            agent.bundle_location,
            agent.version,
            agent.kind,
            agent.created_by,
            agent.project_id,
        )
        if agent is not None
        else None
    )


async def _ready_role_session(
    factory: FactoryRuntime, project_id: str, identity_id: str, started: RoleSessionReply
) -> RoleSessionReply:
    def live_selection(session: Conversation | None) -> bool:
        return (
            session is not None
            and not session.archived
            and not is_session_closed(session.labels, session.title)
            and session.project_id == project_id
            and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity_id
        )

    try:
        selected = await factory.wait_identity_session_ready(
            started.session_id, label_keys=ROLE_LIFECYCLE_LABEL_KEYS
        )
    except OmnigentError as exc:
        if exc.code == ErrorCode.CONFLICT:
            selected = (
                await asyncio.to_thread(
                    factory._sessions.get_conversation,
                    started.session_id,
                    label_keys=ROLE_LIFECYCLE_LABEL_KEYS,
                )
                if factory._sessions is not None
                else None
            )
            if not live_selection(selected):
                await asyncio.to_thread(
                    factory.identities.release_active_session,
                    project_id,
                    identity_id,
                    started.session_id,
                )
        raise
    if not live_selection(selected):
        await asyncio.to_thread(
            factory.identities.release_active_session, project_id, identity_id, started.session_id
        )
        raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
    return started


async def _adopt_role_session(
    factory: FactoryRuntime,
    role_sessions: RoleSessions,
    project_id: str,
    identity_id: str,
    expected: str | None,
    started: RoleSessionReply,
) -> RoleSessionReply:
    async def discard_candidate() -> None:
        if not started.joined:
            try:
                await role_sessions.discard(started.session_id)
            except Exception:
                _record_kept_role_session()
                _logger.warning(
                    "Failed to archive losing role session %s",
                    started.session_id,
                    exc_info=True,
                )

    try:
        bound = await asyncio.to_thread(
            factory.identities.set_active_session,
            project_id,
            identity_id,
            started.session_id,
            expected=expected,
        )
        if not bound:
            current = await asyncio.to_thread(
                factory.identities.get_identity, project_id, identity_id
            )
            if current is not None and current.active_session_id is None:
                bound = await asyncio.to_thread(
                    factory.identities.set_active_session,
                    project_id,
                    identity_id,
                    started.session_id,
                    expected=None,
                )
    except OmnigentError as exc:
        if exc.code in {ErrorCode.UNAUTHORIZED, ErrorCode.CONFLICT}:
            await discard_candidate()
        raise
    if not bound:
        # Another process may have created a different session for the same start.
        await discard_candidate()
        winner = await asyncio.to_thread(factory.identities.get_identity, project_id, identity_id)
        if winner is None or winner.active_session_id is None:
            raise OmnigentError("The role start changed; retry", code=ErrorCode.CONFLICT)
        started = RoleSessionReply(session_id=winner.active_session_id, joined=True)
    return await _ready_role_session(factory, project_id, identity_id, started)


class HostDiscoveryPending(OmnigentError):
    """An owner-host scan needs another bounded pass before deciding placement."""

    def __init__(self) -> None:
        super().__init__(
            "Host discovery is still in progress; retry shortly", code=ErrorCode.RUNNER_UNAVAILABLE
        )


def unplaced_native_role_session(factory: FactoryRuntime, session: Conversation) -> bool:
    """Recognize stranded built-in templates without changing intentional SDK sessions."""
    if session.host_id is not None or session.runner_id is not None or not session.agent_id:
        return False
    agent = factory.agent_store.get(session.agent_id) if factory.agent_store else None
    return bool(
        agent
        and agent.operator_authored
        and agent.name in {native.agent_name for native in NATIVE_CODING_AGENTS}
    )


def role_host_id(request: Request, project: Any, identity: ProjectIdentity) -> str | None:
    """Use saved placement, then an ordinary connected host belonging to the owner."""
    saved = identity.session_overrides.get("host_id") or project.config.get("host_id")
    if saved == "__sandbox__":
        return None
    if saved:
        return saved
    store = request.app.state.host_store
    if store is None:
        return None
    selected = request.app.state.factory.role_host_discovery.select(
        store, project.user_id or RESERVED_USER_LOCAL, project.id
    )
    if selected.next_after is not None:
        raise HostDiscoveryPending()
    return selected.host.host_id if selected.host else None


def default_project_agent(
    request: Request, factory: FactoryRuntime, host_id: str | None
) -> Agent | None:
    """Choose the first registered native agent the selected host can run."""
    registry = request.app.state.host_registry
    host = registry.get(host_id) if host_id else None
    stored = (
        request.app.state.host_store.get_host(host_id)
        if host_id and host is None and request.app.state.host_store
        else None
    )
    readiness = (
        (host.hello.configured_harnesses or {})
        if host
        else (stored.configured_harnesses or {})
        if stored
        else {}
    )
    suppressed = getattr(request.app.state, "suppressed_agent_names", ())
    for native in NATIVE_CODING_AGENTS:
        if native.agent_name in suppressed:
            continue
        ready = readiness.get(native.harness)
        if ready is not None and ready not in (True, "cli-unresponsive"):
            continue
        agent = factory.agent_store.get_by_name(native.agent_name) if factory.agent_store else None
        if agent is not None and agent.operator_authored:
            return agent
    return None


async def role_session_placement(
    request: Request, fields: dict[str, Any], user_id: str | None
) -> dict[str, Any]:
    """Resolve a missing host workspace where the session plane owns its tunnel."""
    host_id = fields.get("host_id")
    if not host_id or fields.get("workspace"):
        return fields
    from omnigent.server.routes._session_create_validation import _authorize_host_for_workspace
    from omnigent.server.routes._workspace_validation import _ask_host_stat

    registry = request.app.state.host_registry
    await _authorize_host_for_workspace(
        user_id=user_id,
        host_id=host_id,
        host_store=request.app.state.host_store,
        host_registry=registry,
    )
    host = registry.get(host_id)
    if host is None:
        raise OmnigentError(
            "Connect the project's host to start this role",
            code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
        )
    home = await _ask_host_stat(host_registry=registry, host_conn=host, path="~")
    if not home.get("exists") or home.get("type") != "directory" or not home.get("canonical_path"):
        raise OmnigentError(
            "Choose an available project working directory", code=ErrorCode.INVALID_INPUT
        )
    return {**fields, "workspace": home["canonical_path"]}


async def start_identity_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    automatic: bool = False,
    required_host_id: str | None = None,
) -> dict[str, Any]:
    manager_start = (
        not caller.is_owner
        and identity_key(identity_id) == LEAD_IDENTITY_UUID
        and caller.level >= LEVEL_MANAGE
        and caller.source_session_id is None
        and caller.level_cap is None
    )
    if not caller.is_owner and not manager_start:
        raise OmnigentError(
            "Only the project owner can start an identity's session", code=ErrorCode.FORBIDDEN
        )
    # The role transport owns the shared create flight and its borrowed candidates.
    scope = (
        await asyncio.to_thread(request.app.state.factory_owner_scope, caller.project.user_id)
        if manager_start or current_account_user() is None
        else nullcontext()
    )
    starter_authority = RoleSessionAuthority.capture() if manager_start else None
    with ExitStack() as stack:
        if starter_authority is not None:
            stack.enter_context(
                target_account_scope(starter_authority.user_id, starter_authority.generation)
            )
        stack.enter_context(scope)
        return await _start_identity_session(
            request,
            factory,
            replace(caller, user_id=caller.project.user_id) if manager_start else caller,
            identity_id,
            started_by=caller.user_id if manager_start else None,
            starter_authority=starter_authority,
            automatic=automatic,
            required_host_id=required_host_id,
        )


async def _start_identity_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    started_by: str | None = None,
    starter_authority: RoleSessionAuthority | None = None,
    automatic: bool = False,
    required_host_id: str | None = None,
) -> dict[str, Any]:
    """Resume the identity's live session, or start one.

    ``created`` says whether a session started; when two starts race, both report
    the one that won.

    :raises OmnigentError: ``FORBIDDEN`` for anyone but the owner or, for any
        identity but the Lead, the owner's verified agent sessions in the project;
        ``NOT_FOUND`` without the identity; ``INVALID_INPUT`` for a retired identity
        or settings the session can't start with.
    """
    # Only a person may start the Lead: its owner or a Manager. Other roles also allow
    # the owner's verified agents; a Manager's agents and capped sessions never qualify.
    if not caller.is_owner:
        raise OmnigentError(
            "Only the project owner can start an identity's session", code=ErrorCode.FORBIDDEN
        )
    if request.app.state.role_sessions is None:
        raise OmnigentError(
            "The project plane needs a session-plane client to start role sessions",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    await asyncio.to_thread(
        factory.require_coordination, caller.source_session_id, "Starting identity sessions"
    )
    project = caller.project

    async def require_starter_access() -> None:
        if started_by is not None:
            level = await asyncio.to_thread(factory.project_level, project, started_by)
            if level is None or level < LEVEL_MANAGE:
                raise OmnigentError(
                    "Only the project owner or a Manager can start the Lead in person",
                    code=ErrorCode.FORBIDDEN,
                )

    def check_existing_start() -> ProjectIdentity:
        identity = factory.identities.get_identity(project.id, identity_id)
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        factory.check_identity_start(
            project,
            identity,
            source_session_id=caller.source_session_id,
            from_agent=caller.source_session_id is not None,
        )
        # Legacy public creates and continuations share pending-start cleanup.
        # Finish it outside the role lock because it may write the session store.
        factory.live_identity_session(project, identity, label_keys=ROLE_LIFECYCLE_LABEL_KEYS)
        return identity

    snapshot = await asyncio.to_thread(check_existing_start)
    if automatic:
        if snapshot.id not in auto_start_roles(factory_settings(project.config)):
            raise OmnigentError(
                "Start this role once before enabling automatic recovery", code=ErrorCode.FORBIDDEN
            )
    else:
        authorized = await asyncio.to_thread(
            factory.settings.set_role_auto_start,
            project.id,
            snapshot.id,
            actor_user_id=caller.user_id,
            actor_level=caller.level,
            source_session_id=caller.source_session_id,
            allowed=True,
        )
        if authorized is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        project = authorized
        factory.wake_role_sessions(project.id, reset=True, identity_id=snapshot.id)

    def join_live(identity: ProjectIdentity) -> RoleSessionReply | None:
        factory.check_identity_start(
            project,
            identity,
            source_session_id=caller.source_session_id,
            from_agent=caller.source_session_id is not None,
        )
        session = (
            factory._sessions.get_conversation(
                identity.active_session_id, label_keys=ROLE_LIFECYCLE_LABEL_KEYS
            )
            if factory._sessions is not None and identity.active_session_id
            else None
        )
        if (
            session is not None
            and not session.archived
            and not is_session_closed(session.labels, session.title)
            and session.project_id == project.id
            and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity.id
            and (
                isinstance(request.app.state.role_sessions, HttpRoleSessions)
                or not unplaced_native_role_session(factory, session)
            )
        ):
            return RoleSessionReply(session_id=session.id, joined=True)
        return None

    async def ready_joined_role(started: RoleSessionReply) -> RoleSessionReply:
        from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY

        ready = await _ready_role_session(factory, project.id, snapshot.id, started)
        if (
            not isinstance(request.app.state.role_sessions, HttpRoleSessions)
            and factory._sessions is not None
        ):
            session = await asyncio.to_thread(
                factory._sessions.get_conversation,
                ready.session_id,
                label_keys=(*ROLE_LIFECYCLE_LABEL_KEYS, REQUESTED_HOST_ID_LABEL_KEY),
            )
            if session is not None and session.host_id is not None:
                connected = (
                    request.app.state.tunnel_registry.get(session.runner_id)
                    if session.runner_id is not None
                    else None
                )
                if connected is None:
                    # Recovery needs the saved repository and MCP-selection labels.
                    session = await asyncio.to_thread(
                        factory._sessions.get_conversation, ready.session_id
                    )
                    if session is not None and session.host_id is not None:
                        from omnigent.planes.inprocess import ensure_role_session_runner

                        await ensure_role_session_runner(
                            request, session, factory._sessions, snapshot.name
                        )
        return ready

    joined = (
        await asyncio.to_thread(
            factory.identities.prepare_session_start, project.id, identity_id, join_live
        )
        if snapshot.active_session_id
        else None
    )
    if joined is not None:
        ready = await ready_joined_role(joined)
        return {
            "object": "project.identity.session",
            "identity_id": api_identity_id(snapshot.id),
            "session_id": ready.session_id,
            "created": False,
        }

    saved_host = snapshot.session_overrides.get("host_id") or project.config.get("host_id")
    host_id = (
        required_host_id
        if required_host_id is not None and not saved_host
        else await asyncio.to_thread(role_host_id, request, project, snapshot)
    )
    if host_id is not None and request.app.state.host_store is not None:
        # Ownership precedes every readiness read, without imposing replica placement here.
        from omnigent.server.routes._host_launch import resolve_host_owner

        await asyncio.to_thread(
            resolve_host_owner,
            user_id=caller.user_id,
            host_id=host_id,
            host_store=request.app.state.host_store,
        )
    if required_host_id is not None and (
        host_id != required_host_id or request.app.state.host_registry.get(host_id) is None
    ):
        raise WrongReplicaError(
            "The role host changed; retry on its owning replica", host_id=required_host_id
        )

    existing = (
        await asyncio.to_thread(
            factory._sessions.get_conversation,
            snapshot.active_session_id,
            label_keys=ROLE_LIFECYCLE_LABEL_KEYS,
        )
        if factory._sessions is not None and snapshot.active_session_id
        else None
    )
    if (
        host_id is not None
        and existing is not None
        and not existing.archived
        and existing.project_id == project.id
        and existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) == snapshot.id
        and await asyncio.to_thread(unplaced_native_role_session, factory, existing)
    ):
        archived = await request.app.state.session_archive(
            request, caller.user_id, existing.id, expected_runner=existing
        )
        if not archived:
            raise OmnigentError("The role's runner changed; retry", code=ErrorCode.CONFLICT)

    def settings_for(identity: ProjectIdentity) -> tuple[IdentityStart, Agent | None]:
        start, agent = factory.identity_session_settings(
            project,
            identity.id,
            explicit={"project_id", "project_identity_id", "title"},
            source_session_id=caller.source_session_id,
            identity=identity,
            check_live=False,
        )
        fields = dict(start.fields)
        configured = fields.get("agent_id") or project.config.get("agent_id")
        if not configured:
            sandbox = saved_host == "__sandbox__" or project.config.get("host_type") == "managed"
            if host_id is None and not sandbox:
                raise OmnigentError(
                    f"Connect a host to start the {identity.name}",
                    code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
                )
            agent = default_project_agent(request, factory, host_id)
            if agent is None:
                raise OmnigentError(
                    f"Choose an agent for the {identity.name}"
                    if host_id
                    else f"Connect a host to start the {identity.name}",
                    code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
                )
            if not usable_by_identities(agent, project):
                raise OmnigentError(
                    "Choose an agent for this role", code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED
                )
            fields["agent_id"] = agent.id
        return IdentityStart(start.identity_id, fields, start.active_session_id), agent

    def resolve_settings() -> tuple[IdentityStart, Agent | None] | None:
        existing = (
            factory._sessions.get_conversation(
                snapshot.active_session_id, label_keys=ROLE_LIFECYCLE_LABEL_KEYS
            )
            if factory._sessions is not None and snapshot.active_session_id is not None
            else None
        )
        if (
            existing is not None
            and not existing.archived
            and not is_session_closed(existing.labels, existing.title)
            and existing.project_id == project.id
            and existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) == snapshot.id
        ):
            return None
        settings = settings_for(snapshot)
        if settings[1] is not None:
            require_agent_keeps_approval(factory, settings[1], snapshot.name)
        return settings

    # Artifact reads can block on remote storage. Only database revalidation belongs
    # inside the start snapshot transaction, after the selected artifact has been checked.
    validated = await asyncio.to_thread(resolve_settings)
    sdk_tool_start = False
    if not automatic and caller.source_session_id is not None and not saved_host and validated:
        from omnigent.harness_aliases import is_native_harness
        from omnigent.runtime.agent_cache import resolve_agent_harness

        agent = validated[1]
        if agent is not None:
            harness = await asyncio.to_thread(
                resolve_agent_harness,
                agent,
                validated[0].fields.get("harness_override"),
                factory.agent_cache,
            )
            sdk_tool_start = bool(harness) and harness != "auto" and not is_native_harness(harness)
    placement = (
        {"host_id": host_id, "host_type": "external"}
        if host_id
        and not sdk_tool_start
        and not isinstance(request.app.state.role_sessions, HttpRoleSessions)
        else {}
    )
    client_surface = resolve_session_surface(request.headers)
    browser_labels = (
        browser_agent_tools_creation_labels(request.headers) if started_by is None else {}
    )

    def prepare(
        identity: ProjectIdentity,
    ) -> tuple[str | None, RoleSessionRequest | RoleSessionReply]:
        factory.check_identity_start(
            project,
            identity,
            source_session_id=caller.source_session_id,
            from_agent=caller.source_session_id is not None,
        )
        existing = (
            factory._sessions.get_conversation(
                identity.active_session_id, label_keys=ROLE_LIFECYCLE_LABEL_KEYS
            )
            if factory._sessions is not None and identity.active_session_id is not None
            else None
        )
        if (
            existing is not None
            and not existing.archived
            and not is_session_closed(existing.labels, existing.title)
            and existing.project_id == project.id
            and existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity.id
        ):
            return identity.active_session_id, RoleSessionReply(
                session_id=existing.id, joined=True
            )
        if factory._project_store is not None:
            current = factory._project_store.get(project.id, user_id=project.user_id)
            if current is None or current.config != project.config:
                raise OmnigentError("The project settings changed; retry", code=ErrorCode.CONFLICT)
        _, agent = settings_for(identity)
        if (
            validated is None
            or identity.agent_id != snapshot.agent_id
            or identity.session_overrides != snapshot.session_overrides
            or _agent_launch_settings(agent) != _agent_launch_settings(validated[1])
        ):
            raise OmnigentError("The role settings changed; retry", code=ErrorCode.CONFLICT)
        fields = {**validated[0].fields, **placement}
        for field in ("agent_id", "workspace", "git"):
            if field not in fields and field in project.config:
                fields[field] = project.config[field]
        if not fields.get("agent_id"):
            raise OmnigentError(
                f"Connect a host to start the {identity.name}",
                code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
            )
        from omnigent.factory.role_launch import require_role_launch_flags

        require_role_launch_flags(project.config.get("terminal_launch_args"))
        expected = identity.active_session_id
        return expected, RoleSessionRequest(
            workspace_id=current_workspace_id(),
            project_id=project.id,
            identity_id=identity.id,
            start_key=identity_start_key(
                identity.id,
                expected,
                {
                    **fields,
                    "agent_revision": (agent.bundle_location, agent.version) if agent else None,
                },
                generated_worktree=with_project_defaults(
                    identity.session_overrides, project.config
                ).get("use_worktree")
                is True,
            ),
            user_id=caller.user_id,
            title=identity.name,
            fields=fields,
            identity_source=caller.source_session_id,
            authority=RoleSessionAuthority.capture(),
            client_surface=client_surface,
            browser_agent_tools=browser_labels.get(BROWSER_AGENT_TOOLS_LABEL),
            started_by=started_by,
            starter_authority=starter_authority,
        )

    expected, create_request = await asyncio.to_thread(
        factory.identities.prepare_session_start, project.id, identity_id, prepare
    )
    if isinstance(create_request, RoleSessionReply):
        await require_starter_access()
        started = await ready_joined_role(create_request)
    else:
        await require_starter_access()
        role_sessions = request.app.state.role_sessions
        pending = asyncio.create_task(role_sessions.create(create_request))

        async def finish_pending() -> None:
            remote = isinstance(role_sessions, HttpRoleSessions)
            while True:
                try:
                    ready = await pending
                    break
                except OmnigentError as exc:
                    if not remote or exc.code != ErrorCode.RUNNER_UNAVAILABLE:
                        raise
                    # Retry only this key; an HTTP reply can no longer prove private creation.
                    await asyncio.sleep(1)
                    try:
                        ready = await role_sessions.create(create_request, recovering=True)
                        break
                    except OmnigentError as retry:
                        if retry.code != ErrorCode.RUNNER_UNAVAILABLE:
                            raise
            if remote:
                ready = ready.model_copy(update={"joined": True})
            await _adopt_role_session(
                factory, role_sessions, project.id, snapshot.id, expected, ready
            )

        try:
            async with asyncio.timeout(
                _ROLE_START_WAIT if isinstance(role_sessions, HttpRoleSessions) else None
            ):
                started = await asyncio.shield(pending)
        except (TimeoutError, asyncio.CancelledError, OmnigentError) as exc:
            if not isinstance(role_sessions, HttpRoleSessions) and not isinstance(
                exc, asyncio.CancelledError
            ):
                raise
            if isinstance(exc, OmnigentError) and exc.code != ErrorCode.RUNNER_UNAVAILABLE:
                raise
            authority = create_request.authority
            key = (
                create_request.workspace_id,
                create_request.project_id,
                create_request.identity_id,
                create_request.user_id,
                authority.generation if authority else None,
                create_request.start_key,
            )
            if not factory.finish_role_start(key, finish_pending):
                pending.cancel()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise OmnigentError(
                "The role session is still starting; retry the request",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
        started = await _adopt_role_session(
            factory, role_sessions, project.id, snapshot.id, expected, started
        )
    return {
        "object": "project.identity.session",
        "identity_id": api_identity_id(snapshot.id),
        "session_id": started.session_id,
        "created": not started.joined,
    }


def create_identity_session_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    # The start checks the project's owner itself, by id rather than by level.
    owner = Annotated[FactoryCaller, Depends(gate(access))]

    @router.post("/projects/{project_id}/identities/{identity_id}/session")
    async def start_session(
        request: Request,
        identity_id: Annotated[str, Path(max_length=_ID_MAX_CHARS)],
        caller: owner,
    ) -> dict[str, Any]:
        """Resume the identity's live session, or start one.

        The owner may start any identity in person, and Managers may start the Lead.
        The owner's verified agents in the project may start any identity but the Lead.
        """
        factory = factory_for(request, caller.project.user_id)
        if await request.body():
            try:
                empty_object = await request.json() == {}
            except (ValueError, RecursionError):
                empty_object = False
            if not empty_object:
                raise HTTPException(status_code=422, detail="This route accepts no launch fields")
        return await start_identity_session(request, factory, caller, identity_id)

    @router.post("/projects/{project_id}/identities/{identity_id}/session/stop")
    async def stop_session(
        request: Request,
        identity_id: Annotated[str, Path(max_length=_ID_MAX_CHARS)],
        caller: owner,
    ) -> dict[str, Any]:
        factory = factory_for(request, caller.project.user_id)
        if (
            identity_key(identity_id) != LEAD_IDENTITY_UUID
            or caller.level < LEVEL_MANAGE
            or caller.source_session_id is not None
            or caller.level_cap is not None
        ):
            raise OmnigentError(
                "Only the project owner or a Manager can stop the Lead in person",
                code=ErrorCode.FORBIDDEN,
            )
        identity = await asyncio.to_thread(
            factory.identities.get_identity, caller.project.id, identity_id
        )
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        conversations = factory.conversation_store
        if conversations is None:
            raise OmnigentError(
                "Session storage is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        session = (
            await asyncio.to_thread(
                conversations.get_conversation,
                identity.active_session_id,
                label_keys=(PROJECT_IDENTITY_LABEL_KEY,),
            )
            if identity.active_session_id
            else None
        )
        stopped = False
        if session is not None:
            if (
                session.project_id != caller.project.id
                or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != identity.id
            ):
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
            if not caller.is_owner:
                level = await asyncio.to_thread(
                    factory.project_level, caller.project, caller.user_id
                )
                if level is None or level < LEVEL_MANAGE:
                    raise OmnigentError(
                        "Only the project owner or a Manager can stop the Lead in person",
                        code=ErrorCode.FORBIDDEN,
                    )
            actor = RoleSessionAuthority.capture()
            with ExitStack() as stack:
                if actor is not None and not caller.is_owner:
                    stack.enter_context(target_account_scope(actor.user_id, actor.generation))
                if not caller.is_owner or current_account_user() is None:
                    stack.enter_context(
                        await asyncio.to_thread(
                            request.app.state.factory_owner_scope, caller.project.user_id
                        )
                    )
                stopped = await request.app.state.session_archive(
                    request,
                    caller.project.user_id,
                    session.id,
                    expected_runner=session,
                    expected_identity=(caller.project.id, identity.id),
                    stopped_by=caller.user_id if not caller.is_owner else None,
                )
            if not stopped:
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
        return {
            "object": "project.identity.session",
            "session_id": session.id if session else None,
            "stopped": stopped,
        }

    return router
