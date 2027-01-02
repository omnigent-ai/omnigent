"""Starting or resuming the session an identity, the Lead included, works in.

An identity's sessions run with the project owner's credentials. The owner starts
any identity's session in person; Managers may also start the Lead in person and
get one initial start for a role they create, and on a verified team's project start
any identity's session in person, still with the owner's credentials. The
owner's verified agent sessions and the current router session in the project start
any but the Lead's. Each start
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
import functools
import logging
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import replace
from typing import Annotated, Any, NamedTuple
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException, Path, Request

from omnigent.db.account_authority import current_account_user, target_account_scope
from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Agent, Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import (
    FactoryAccess,
    FactoryAuthority,
    FactoryCaller,
    creator_controls,
    factory_for,
    manager_in_person,
)
from omnigent.factory.agent_rules import require_agent_keeps_approval, usable_by_identities
from omnigent.factory.agent_selection import resolve_fallback_agent
from omnigent.factory.identities import _RoleAgents, identity_launch_settings, router_identity
from omnigent.factory.identity_store import (
    IDENTITY_PAGE_MAX,
    LEAD_IDENTITY_UUID,
    ROUTER_SETTING,
    ProjectIdentity,
    api_identity_id,
    identity_key,
)
from omnigent.factory.module import gate
from omnigent.factory.notifications import TurnActor, turn_level
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.role_agents import (
    default_role_agent,
    effective_native_copy,
    mint_role_copy,
    native_copy_id,
    native_role_copy_source,
    role_agent_id,
    split_agent_reference,
)
from omnigent.factory.runtime import FactoryRuntime, IdentityStart, role_session_event
from omnigent.factory.session_overlay import (
    SANDBOX_HOST_CHOICE,
    identity_start_key,
    uses_sandbox_placement,
    with_project_defaults,
)
from omnigent.factory.ticket_store import parse_id
from omnigent.inference_config import normalize_inference_harness
from omnigent.native.native_coding_agents import native_coding_agent_for_agent_name
from omnigent.planes.api import (
    RoleSessionAuthority,
    RoleSessionReply,
    RoleSessionRequest,
    RoleSessions,
)
from omnigent.planes.http_client import HttpRoleSessions, _record_kept_role_session
from omnigent.planes.session_harness import (
    resolve_continuation_harness,
    resolve_session_harness,
)
from omnigent.runtime import pending_elicitations
from omnigent.server.auth import LEVEL_MANAGE, RESERVED_USER_LOCAL
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
    STARTUP_LABEL,
    STARTUP_SETTLED_BY_LABEL,
    runner_seen_is_fresh,
)
from omnigent.telemetry.surface import resolve_session_surface
from omnigent.tools.browser_agent_tools import (
    BROWSER_AGENT_TOOLS_LABEL,
    browser_agent_tools_creation_labels,
)
from omnigent.util.backoff import retry_delay
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

_ID_MAX_CHARS = 64
_ROLE_START_WAIT = 40.0
# A pending start retries an unavailable session plane after 1 s, then backs off to once a minute.
_PENDING_RETRY_BASE_S = 1.0
_PENDING_RETRY_MAX_S = 60.0


def unbound_sandbox_start(
    session: Conversation,
    *,
    sandbox_placement: bool,
    launch_pending: Callable[[], bool] | None = None,
) -> bool:
    """Whether a sandbox role is starting or failed before its host and runner bind."""
    return (
        session.host_id is None
        and session.runner_id is None
        and sandbox_placement
        and (
            session.labels.get(STARTUP_LABEL) in {"pending", "failed"}
            or (launch_pending is not None and launch_pending())
        )
    )


class _IdentityLifecycleLock:
    """Let Starts share their create flight; replacements wait for exclusive use."""

    def __init__(self) -> None:
        self._exclusive = asyncio.Lock()
        self._starts = 0
        self._starts_finished = asyncio.Event()
        self._starts_finished.set()

    @asynccontextmanager
    async def start(self) -> AsyncIterator[None]:
        async with self._exclusive:
            self._starts += 1
            self._starts_finished.clear()
        try:
            yield
        finally:
            self._starts -= 1
            if not self._starts:
                self._starts_finished.set()

    async def wait_for_starts(self, timeout: float) -> None:
        await asyncio.wait_for(self._starts_finished.wait(), timeout=timeout)

    async def acquire(self) -> None:
        await self._exclusive.acquire()
        try:
            await self._starts_finished.wait()
        except BaseException:
            self._exclusive.release()
            raise

    def release(self) -> None:
        self._exclusive.release()


_identity_lifecycle_locks: WeakValueDictionary[tuple[int, str, str], _IdentityLifecycleLock] = (
    WeakValueDictionary()
)


def _identity_lifecycle_key(project_id: str, identity_id: str) -> tuple[int, str, str]:
    return current_workspace_id(), project_id, identity_key(identity_id) or identity_id


def _identity_lifecycle_lock(project_id: str, identity_id: str) -> _IdentityLifecycleLock:
    key = _identity_lifecycle_key(project_id, identity_id)
    lock = _identity_lifecycle_locks.get(key)
    if lock is None:
        lock = _IdentityLifecycleLock()
        _identity_lifecycle_locks[key] = lock
    return lock


async def wait_for_local_role_starts(project_id: str, identity_id: str) -> None:
    """Let local starts adopt their session before a background sandbox handoff."""
    lifecycle = _identity_lifecycle_locks.get(_identity_lifecycle_key(project_id, identity_id))
    if lifecycle is not None:
        try:
            await lifecycle.wait_for_starts(_ROLE_START_WAIT)
        except TimeoutError:
            # The locked handoff still requires the successor to be active.
            _logger.info(
                "Timed out waiting for role starts in project %s for %s", project_id, identity_id
            )


class _CopyClaim(NamedTuple):
    """A role copy the start must give its role: *source* copied under *copy_id*."""

    source: Agent
    copy_id: str


#: Claim rounds a start may run. A host change during a copy may need one more round;
#: a start that still needs a claim after these is refused rather than run unclaimed.
_ROLE_COPY_CLAIM_ROUNDS = 2


class _RoleSettings(NamedTuple):
    """A role's start settings, resolved against the host it starts on.

    :param start: The create fields and the identity's active session.
    :param agent: The agent the session runs.
    :param claim: The role copy this start must claim before it runs, or ``None``.
    """

    start: IdentityStart
    agent: Agent | None
    claim: _CopyClaim | None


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
            and not is_session_closed(session.labels, session.title, conversation_id=session.id)
            and session.project_id == project_id
            and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity_id
        )

    try:
        selected = await factory.wait_identity_session_ready(started.session_id)
    except OmnigentError as exc:
        if exc.code == ErrorCode.CONFLICT:
            selected = (
                await asyncio.to_thread(factory._sessions.get_conversation, started.session_id)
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


async def bind_role_session(
    factory: FactoryRuntime,
    project_id: str,
    identity_id: str,
    expected: str | None,
    session_id: str,
) -> bool:
    """Claim the role, including when the previous session was deleted during creation."""
    bound = await asyncio.to_thread(
        factory.identities.set_active_session,
        project_id,
        identity_id,
        session_id,
        expected=expected,
    )
    if not bound:
        current = await asyncio.to_thread(factory.identities.get_identity, project_id, identity_id)
        if current is not None and current.active_session_id is None:
            bound = await asyncio.to_thread(
                factory.identities.set_active_session,
                project_id,
                identity_id,
                session_id,
                expected=None,
            )
    return bound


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

    from omnigent.planes.inprocess import LocalRoleSessionReply

    try:
        bound = (
            started.bound
            if isinstance(started, LocalRoleSessionReply)
            else await bind_role_session(
                factory, project_id, identity_id, expected, started.session_id
            )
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


def _role_agent_launch_settings(
    project: Project,
    identity: ProjectIdentity,
    *,
    agent: Agent | None = None,
    spec: AgentSpec | None = None,
    project_agent_harness: str | None = None,
) -> dict[str, Any]:
    """Keep sandbox placement while merging settings for the role's agent choice."""
    saved_host = identity.session_overrides.get("host_id") or project.config.get("host_id")
    sandbox = saved_host == SANDBOX_HOST_CHOICE or uses_sandbox_placement(
        identity.session_overrides, project.config
    )
    settings = identity_launch_settings(
        project,
        identity,
        managed=sandbox,
        agent=agent,
        spec=spec,
        project_agent_harness=project_agent_harness,
    )
    settings["host_id"] = SANDBOX_HOST_CHOICE if sandbox else saved_host
    return settings


def default_project_agent(
    request: Request | None,
    factory: FactoryRuntime,
    host_id: str | None,
    *,
    project: Project,
    configured_harnesses: Mapping[str, object] | None,
    by_name: dict[str, Agent | None] | None = None,
    router_session: Conversation | None = None,
) -> tuple[Agent | None, list[str]]:
    """Choose a registered default, reusing name lookups and a validated router session."""
    suppressed = getattr(request.app.state, "suppressed_agent_names", ()) if request else ()
    cache = by_name if by_name is not None else {}

    def lookup(name: str) -> Agent | None:
        if name not in cache:
            cache[name] = factory.agent_store.get_by_name(name) if factory.agent_store else None
        return cache[name]

    if host_id == SANDBOX_HOST_CHOICE and request is not None:
        # A sibling gets a fresh sandbox; the live router reports the image's harnesses.
        # During the first Lead start there is no sandbox report yet.
        hosts = getattr(request.app.state, "host_store", None)
        router = router_session
        if router is None and hosts is not None:
            router = factory.live_router_session(project)
        host = hosts.get_host(router.host_id) if hosts and router and router.host_id else None
        configured_harnesses = (
            host.configured_harnesses if host and host.sandbox_provider else None
        )
    curation = getattr(request.app.state, "picker_curation", None) if request else None
    return resolve_fallback_agent(
        default_agent_name=curation.default_agent_name if curation else None,
        lookup=lookup,
        usable=lambda agent: usable_by_identities(agent, project),
        configured_harnesses=configured_harnesses if host_id else None,
        agent_cache=factory.agent_cache,
        suppressed_agent_names=suppressed,
    )


@contextmanager
def _identity_session_attempt(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    trigger: str,
    stop: bool = False,
    session_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    # "_trigger", "_resumed" and "_report" are for telemetry only; they never reach the reply.
    result: dict[str, Any] = {"session_id": session_id, "_trigger": trigger}
    try:
        yield result
    except Exception as exc:
        result.pop("_trigger", None)
        result.pop("_resumed", None)
        # A retry that joined a late start shares its one failure report with the finisher.
        report = result.pop("_report", None)
        if result.pop("deferred", False) or not factory.claim_role_start_report(
            report, succeeded=False
        ):
            raise
        _logger.warning(
            "Factory role session stop failed" if stop else "Factory role session start failed",
            extra=role_session_event(
                "factory_role_session_stopped" if stop else "factory_role_session_start_failed",
                project_id=caller.project.id,
                identity_id=identity_id,
                session_id=result.get("session_id"),
                trigger=trigger,
                error=exc,
                **({"outcome": "failed"} if stop else {}),
            ),
        )
        raise
    result.pop("_trigger", None)
    result.pop("_report", None)
    resumed = result.pop("_resumed", False)
    if stop:
        _logger.info(
            "Factory role session stopped",
            extra=role_session_event(
                "factory_role_session_stopped",
                project_id=caller.project.id,
                identity_id=identity_id,
                session_id=result.get("session_id"),
                trigger=trigger,
                outcome="succeeded" if result.get("session_id") else "no_session",
            ),
        )
    elif not result.pop("deferred", False):
        factory.record_identity_session_started(
            project_id=caller.project.id,
            # Like ticket usage: the person who acted, never an agent turn's audit asker.
            user_id=None if caller.source_session_id else caller.user_id,
            identity_id=identity_id,
            session_id=result["session_id"],
            created=not resumed,
            trigger=trigger,
        )


async def start_identity_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    created_identity_id: str | None = None,
    trigger: str | None = None,
) -> dict[str, Any]:
    trigger = trigger or ("automatic" if caller.source_session_id is not None else "manual")
    with _identity_session_attempt(factory, caller, identity_id, trigger=trigger) as result:
        result.update(
            await _authorized_start_identity_session(
                request,
                factory,
                caller,
                identity_id,
                created_identity_id=created_identity_id,
                attempt=result,
            )
        )
    return result


async def _authorized_start_identity_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    created_identity_id: str | None = None,
    attempt: dict[str, Any],
) -> dict[str, Any]:
    @functools.cache
    def project_router() -> str | None:
        # One identity-page read names the router for the request; the final check rereads.
        return router_identity(factory, caller.project)

    def is_live_router(*, refresh_project: bool = False) -> bool:
        project = (
            factory.project(caller.project.id, refresh_gate=False)
            if refresh_project
            else caller.project
        )
        if project is None:
            return False
        router_id = router_identity(factory, project) if refresh_project else project_router()
        router = (
            factory.identities.get_identity(project.id, router_id)
            if router_id is not None
            else None
        )
        live = (
            factory.live_identity_session(project, router, read_only=True)
            if router is not None
            else None
        )
        return live is not None and live.id == caller.source_session_id

    router_start = (
        not caller.is_owner
        and caller.source_session_id is not None
        and await asyncio.to_thread(is_live_router)
    )
    # A Manager in person starts the Lead or a role they just created, and on a verified
    # team's project any role. Only that last start reads the team, before any lock.
    manager_start = (
        not caller.is_owner
        and manager_in_person(caller)
        and (
            identity_key(identity_id) == LEAD_IDENTITY_UUID
            or identity_id == created_identity_id
            or await asyncio.to_thread(creator_controls, factory, caller, needed=True)
        )
    )
    audit_router_start = router_start or (
        caller.user_id not in (None, caller.project.user_id)
        and caller.source_session_id is not None
        and await asyncio.to_thread(is_live_router)
    )
    delegated_start = manager_start or audit_router_start
    started_by = (
        caller.user_id
        if delegated_start
        or (caller.source_session_id is not None and caller.user_id != caller.project.user_id)
        else None
    )
    if not caller.is_owner and not manager_start and not router_start:
        raise OmnigentError(
            "Only the project owner can start an identity's session", code=ErrorCode.FORBIDDEN
        )
    # The role transport owns the shared create flight and its borrowed candidates.
    scope = (
        await asyncio.to_thread(request.app.state.factory_owner_scope, caller.project.user_id)
        if delegated_start or current_account_user() is None
        else nullcontext()
    )
    starter_authority = RoleSessionAuthority.capture() if delegated_start else None
    with ExitStack() as stack:
        if starter_authority is not None:
            stack.enter_context(
                target_account_scope(starter_authority.user_id, starter_authority.generation)
            )
        stack.enter_context(scope)
        async with _identity_lifecycle_lock(caller.project.id, identity_id).start():
            return await _start_identity_session(
                request,
                factory,
                replace(caller, authority=FactoryAuthority(caller.project.user_id))
                if manager_start or router_start
                else caller,
                identity_id,
                attempt=attempt,
                started_by=started_by,
                starter_authority=starter_authority,
                router_start=router_start,
                router_check=(lambda: is_live_router(refresh_project=True))
                if router_start
                else None,
                project_router=project_router,
            )


async def replace_identity_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    expected_session_id: str,
) -> dict[str, Any]:
    trigger = "automatic" if caller.source_session_id is not None else "manual"
    with _identity_session_attempt(factory, caller, identity_id, trigger=trigger) as result:
        result.update(
            await _replace_identity_session(
                request, factory, caller, identity_id, expected_session_id, attempt=result
            )
        )
    return result


async def _replace_identity_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    expected_session_id: str,
    *,
    attempt: dict[str, Any],
) -> dict[str, Any]:
    """Continue a stuck teammate in its workspace, or retry an unbound sandbox launch."""
    replace_session = getattr(request.app.state, "role_session_replace", None)
    if replace_session is None:
        raise OmnigentError(
            "Restart isn't available when the project and session planes run separately",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    source_session_id = caller.source_session_id
    if source_session_id is None:
        raise OmnigentError(
            "Only the project's current Lead can restart a teammate",
            code=ErrorCode.FORBIDDEN,
        )
    await asyncio.to_thread(
        factory.require_coordination, source_session_id, "Restarting identity sessions"
    )
    actor = TurnActor(caller.user_id, caller.level_cap)

    def current_target() -> tuple[Any, ProjectIdentity, Conversation, Conversation | None]:
        if not factory.may_be_enabled() or not factory.enabled_for(caller.project.user_id):
            raise OmnigentError("Factory is no longer enabled", code=ErrorCode.FORBIDDEN)
        project = factory.project(caller.project.id, refresh_gate=False)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if not factory.project_active(project):
            raise OmnigentError("Factory is no longer enabled", code=ErrorCode.FORBIDDEN)
        level = turn_level(factory, project, actor)
        if level is None:
            raise OmnigentError(
                "The initiating actor's project access changed; retry",
                code=ErrorCode.FORBIDDEN,
            )
        router_identities = factory.identities.list_identities(
            project.id, limit=IDENTITY_PAGE_MAX
        ).items
        lead_id = router_identity(factory, project, router_identities)
        lead = (
            factory.identities.get_identity(project.id, lead_id) if lead_id is not None else None
        )
        source = (
            factory.live_identity_session(project, lead, read_only=True)
            if lead is not None
            else None
        )
        target = factory.identities.get_identity(project.id, identity_id)
        if lead is None or source is None or source.id != source_session_id or target is None:
            raise OmnigentError(
                "Only the project's current Lead can restart a teammate",
                code=ErrorCode.FORBIDDEN,
            )
        if target.id == lead.id:
            raise OmnigentError("The Lead cannot restart itself", code=ErrorCode.FORBIDDEN)
        # live_router_session requires the canonical Lead, even with a selected router.
        router_session = (
            source
            if any(identity.id == LEAD_IDENTITY_UUID for identity in router_identities)
            and (
                lead.id == LEAD_IDENTITY_UUID
                or lead.id == factory_settings(project.config).get(ROUTER_SETTING)
            )
            else None
        )
        factory.check_identity_start(
            project, target, source_session_id=source_session_id, from_agent=True
        )
        live_session = factory.live_identity_session(project, target, read_only=True)
        if live_session is None:
            raise OmnigentError(
                "This teammate has no live session to restart", code=ErrorCode.CONFLICT
            )
        sessions = factory.conversation_store
        session = sessions.get_conversation(live_session.id) if sessions is not None else None
        if (
            session is None
            or session.id != live_session.id
            or session.archived
            or is_session_closed(session.labels, session.title, conversation_id=session.id)
            or session.project_id != project.id
            or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != target.id
            or PROJECT_IDENTITY_PENDING_LABEL_KEY in session.labels
        ):
            raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
        if session.id != expected_session_id:
            raise OmnigentError(
                "The teammate session changed; use its current session ID",
                code=ErrorCode.CONFLICT,
            )
        if runner_seen_is_fresh(session.runner_last_seen) and (
            pending_elicitations.count_for(session.id) > 0
            or (session.pending_elicitation_count or 0) > 0
        ):
            raise OmnigentError(
                "The teammate is waiting for a person's response",
                code=ErrorCode.CONFLICT,
            )
        if (
            request.app.state.sandbox_config is not None
            and request.app.state.sandbox_config.managed_launch_supported
            and unbound_sandbox_start(
                session,
                sandbox_placement=uses_sandbox_placement(target.session_overrides, project.config),
                launch_pending=lambda: (
                    request.app.state.managed_launches.get(session.id) is not None
                ),
            )
        ):
            return project, target, session, router_session
        if session.host_id is None or session.workspace is None:
            raise OmnigentError(
                "The teammate has no workspace to preserve", code=ErrorCode.CONFLICT
            )
        return project, target, session, router_session

    project, target, session, _router_session = await asyncio.to_thread(current_target)
    # Only a validated session id reaches telemetry, never the caller's text.
    attempt["session_id"] = session.id

    async def replace_bound(
        current_project: Project,
        current_target_identity: ProjectIdentity,
        current_session: Conversation,
        current_router_session: Conversation | None,
    ) -> tuple[str, bool]:
        lifecycle = _identity_lifecycle_lock(current_project.id, current_target_identity.id)

        async def claim() -> bool:
            try:
                async with asyncio.timeout(_ROLE_START_WAIT):
                    await lifecycle.acquire()
            except TimeoutError as exc:
                raise OmnigentError(
                    "The role session is still starting; retry the request",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                ) from exc
            return True

        async def revalidate() -> Conversation:
            nonlocal current_project, current_target_identity, current_router_session
            next_project, next_target, next_session, next_router = await asyncio.to_thread(
                current_target
            )
            if (
                next_project.id != current_project.id
                or next_project.user_id != current_project.user_id
                or next_target.id != current_target_identity.id
                or next_session.host_id != current_session.host_id
                or next_session.workspace != current_session.workspace
            ):
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
            if current_account_user() is not None:
                permissions = request.app.state.permission_store
                if permissions is None:
                    raise OmnigentError(
                        "Account authority is unavailable", code=ErrorCode.UNAUTHORIZED
                    )
                await asyncio.to_thread(
                    permissions.validate_account_authority, current_project.user_id
                )
            current_project, current_target_identity = next_project, next_target
            current_router_session = next_router
            return next_session

        async def release() -> None:
            lifecycle.release()

        async def resolve_launch(current_session: Conversation) -> tuple[str | None, Agent | None]:
            launch_settings = _role_agent_launch_settings(current_project, current_target_identity)
            model_override = launch_settings.get("model")
            source_agent: Agent | None = None
            if model_override is not None:
                explicit, automatic = split_agent_reference(
                    current_project, current_target_identity.id, current_target_identity.agent_id
                )
                role_agents = _RoleAgents(
                    factory,
                    current_project,
                    request,
                    router_session=current_router_session,
                )
                role_agent = await asyncio.to_thread(
                    role_agents.resolve,
                    explicit,
                    launch_settings,
                    role_copy=(current_target_identity.id, automatic) if automatic else None,
                )

                def resolved_launch_settings() -> dict[str, Any]:
                    spec = role_agents.specs.get(role_agent.id) if role_agent is not None else None
                    if spec is None and role_agent is not None:
                        try:
                            spec = role_agents.spec(role_agent, quiet=True)
                        except OmnigentError:
                            spec = None
                    return _role_agent_launch_settings(
                        current_project,
                        current_target_identity,
                        agent=role_agent,
                        spec=spec,
                        project_agent_harness=role_agents.project_harness(memory_only=False),
                    )

                launch_settings = await asyncio.to_thread(resolved_launch_settings)
                model_override = launch_settings.get("model")
                source_agent = role_agent
                if source_agent is None or source_agent.id != current_session.agent_id:
                    if factory.agent_store is None or current_session.agent_id is None:
                        return None, None
                    source_agent = await asyncio.to_thread(
                        factory.agent_store.get, current_session.agent_id
                    )
                if source_agent is None:
                    return None, None
                role_harness = await asyncio.to_thread(
                    resolve_session_harness,
                    replace(
                        current_session,
                        agent_id=role_agent.id if role_agent is not None else None,
                        harness_override=launch_settings.get("harness"),
                    ),
                    agent=role_agent,
                    agent_store=factory.agent_store,
                    agent_cache=factory.agent_cache,
                    preserve_acp_namespace=True,
                )
                source_harness = await asyncio.to_thread(
                    resolve_continuation_harness,
                    current_session,
                    agent=source_agent,
                    agent_store=factory.agent_store,
                    agent_cache=factory.agent_cache,
                    preserve_acp_namespace=True,
                )
                # A continuation keeps its source harness after Team changes the role.
                # Named ACP agents have independent model catalogs.
                if (
                    role_harness is None
                    or source_harness is None
                    or normalize_inference_harness(role_harness)
                    != normalize_inference_harness(source_harness)
                ):
                    model_override = None

            return model_override, source_agent

        return await replace_session(
            request,
            current_session,
            current_project.user_id,
            claim,
            revalidate,
            release,
            resolve_launch,
        )

    async def replace_current() -> tuple[str, bool]:
        # The restart outlives a cancelled caller, so it reports its own outcome.
        attempt["deferred"] = True
        with _identity_session_attempt(
            factory, caller, identity_id, trigger=attempt["_trigger"], session_id=session.id
        ) as restart:
            replacement_id, old_archived = await restart_work(restart)
            restart["session_id"] = replacement_id
        return replacement_id, old_archived

    async def restart_work(restart: dict[str, Any]) -> tuple[str, bool]:
        authority = RoleSessionAuthority.capture()
        scope = await asyncio.to_thread(request.app.state.factory_owner_scope, project.user_id)
        with ExitStack() as stack:
            if authority is not None:
                stack.enter_context(target_account_scope(authority.user_id, authority.generation))
            stack.enter_context(scope)
            (
                current_project,
                current_target_identity,
                current_session,
                current_router,
            ) = await asyncio.to_thread(current_target)
            if (
                current_project.id != project.id
                or current_project.user_id != project.user_id
                or current_target_identity.id != target.id
                or current_session.id != session.id
                or current_session.host_id != session.host_id
                or current_session.workspace != session.workspace
            ):
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
            sessions = factory.conversation_store
            if sessions is None:
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)
            if current_session.host_id is not None:
                return await replace_bound(
                    current_project, current_target_identity, current_session, current_router
                )

            # Archive only if provisioning hasn't bound a workspace in the meantime.
            old_archived = await request.app.state.session_archive(
                request,
                current_project.user_id,
                current_session.id,
                expected_runner=current_session,
                expected_identity=(current_project.id, current_target_identity.id),
                withdraw_startup=True,
            )
            if not old_archived:
                raise OmnigentError("The role session changed; retry", code=ErrorCode.CONFLICT)

        # Start under the original caller's authority, just as a separate Start would.
        started = await _authorized_start_identity_session(
            request,
            factory,
            replace(caller, project=current_project),
            identity_id,
            attempt=restart,
        )
        return started["session_id"], old_archived

    from omnigent.planes.inprocess import finish_role_restart

    replacement_id, old_archived = await finish_role_restart(session, replace_current())
    return {
        "object": "project.identity.session",
        "identity_id": api_identity_id(target.id),
        "session_id": replacement_id,
        "restarted": True,
        "replaced_session_id": session.id,
        "old_session_archived": old_archived,
    }


async def _start_identity_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    identity_id: str,
    *,
    attempt: dict[str, Any],
    started_by: str | None = None,
    starter_authority: RoleSessionAuthority | None = None,
    router_start: bool = False,
    router_check: Callable[[], bool] | None = None,
    project_router: Callable[[], str | None],
) -> dict[str, Any]:
    """Resume the identity's live session, or start one.

    ``created`` says whether a session started; when two starts race, both report
    the one that won.

    :param project_router: The request's memoized read of the project's router id.

    :raises OmnigentError: ``FORBIDDEN`` for anyone but the owner or, for any
        identity but the Lead, the owner's verified agents or current router session;
        ``NOT_FOUND`` without the identity; ``INVALID_INPUT`` for a retired identity
        or settings the session can't start with.
    """
    # Only a person may start the Lead: its owner or a Manager. Other roles also allow
    # the owner's verified agents and the project's current router session.
    if not caller.is_owner and not router_start:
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
        if router_check is not None and not await asyncio.to_thread(router_check):
            raise OmnigentError(
                "Only the project owner or current router can start this identity's session",
                code=ErrorCode.FORBIDDEN,
            )
        if started_by is not None and caller.source_session_id is None:
            level = await asyncio.to_thread(factory.project_level, project, started_by)
            if level is None or level < LEVEL_MANAGE:
                raise OmnigentError(
                    "Only the project owner or a Manager can start this role in person",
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
        factory.live_identity_session(project, identity)
        return identity

    # Saved overrides are checked on save; launch admission covers this derived host.
    snapshot = await asyncio.to_thread(check_existing_start)
    from omnigent.server.routes._host_launch import routed_slice_key
    from omnigent.server.routes._session_create_validation import (
        saved_managed_repository,
        server_sandbox_providers,
    )

    sandbox_providers = server_sandbox_providers(request)

    # One default-agent resolution per host for this start: refreshing settings after a
    # claim, and preparing the session, read the same host's natives again otherwise.
    native_defaults: dict[tuple[str | None, str], tuple[Agent | None, list[str]]] = {}

    def host_native_agent(identity: ProjectIdentity, *, keep_on_miss: bool) -> Agent | None:
        """The native default the identity's host resolves.

        No connected host always refuses the start, as it always has, whether or not
        the role already holds a copy. With *keep_on_miss* (a role on a copy of a
        native default), a connected host that resolves no usable native default
        returns ``None``, and the role keeps its copy; otherwise that refuses too."""
        launch_settings = _role_agent_launch_settings(project, identity)
        saved_host = launch_settings.get("host_id")
        sandbox = saved_host == SANDBOX_HOST_CHOICE
        hosts = request.app.state.host_store
        host = None
        if saved_host and not sandbox and hosts is not None:
            from omnigent.server.routes._host_launch import resolve_host_owner

            host = resolve_host_owner(
                user_id=caller.principal_id, host_id=saved_host, host_store=hosts
            )
        online = (
            hosts.is_online(saved_host)
            if hosts is not None and saved_host and not sandbox
            else hosts.owner_may_have_online_host(project.user_id or RESERVED_USER_LOCAL)
            if hosts is not None and not sandbox
            else False
        )
        if not online and not sandbox:
            raise OmnigentError(
                f"Connect a host to start the {identity.name}",
                code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
            )
        harnesses = host.configured_harnesses if host else None
        memo_key = (saved_host, repr(sorted(harnesses.items())) if harnesses else "")
        if memo_key not in native_defaults:
            native_defaults[memo_key] = default_project_agent(
                request,
                factory,
                SANDBOX_HOST_CHOICE if sandbox else saved_host,
                project=project,
                configured_harnesses=harnesses,
            )
        agent, blocked_harnesses = native_defaults[memo_key]
        if agent is None:
            if keep_on_miss:
                return None
            if blocked_harnesses:
                harnesses = ", ".join(blocked_harnesses)
                raise OmnigentError(
                    "No default agent can run on this host. Install or configure a native "
                    f"harness ({harnesses}) on the host, or choose an available agent "
                    f"for the {identity.name}",
                    code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
                )
            raise OmnigentError(
                f"Choose an agent for the {identity.name}",
                code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
            )
        if not usable_by_identities(agent, project):
            if keep_on_miss:
                return None
            raise OmnigentError(
                "Choose an agent for this role", code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED
            )
        return agent

    def settings_for(
        identity: ProjectIdentity,
        *,
        validate_own_agent: bool = False,
        prepared: IdentityStart | None = None,
    ) -> _RoleSettings:
        # A role in a sandbox project gets its own sandbox, as a person's session there does.
        managed = bool(sandbox_providers) and uses_sandbox_placement(
            identity.session_overrides, project.config
        )
        start, agent = factory.identity_session_settings(
            project,
            identity.id,
            explicit={"project_id", "project_identity_id", "title"},
            source_session_id=caller.source_session_id,
            managed=managed,
            identity=identity,
            check_live=False,
            validate_own_agent=validate_own_agent,
            prepared=prepared,
        )
        fields = dict(start.fields)
        project_agents = dict(start.project_agents)
        if managed:
            # A sandbox clones the project's repository; it has no host path or worktree.
            for field in ("workspace", "git"):
                fields.pop(field, None)
            fields["host_type"] = "managed"
            if (repository := saved_managed_repository(project.config)) is not None:
                fields["workspaces"] = [repository]
            provider = project.config.get("sandbox_provider")
            if isinstance(provider, str) and provider in sandbox_providers:
                fields["sandbox_provider"] = provider
        claim: _CopyClaim | None = None
        # An automatic native copy is inherited: a project with no default follows the
        # host's native default, and a project that names one gives the role its copy of it.
        # A copy of the named default is checked first: its id can equal a native default's.
        configured = project.config.get("agent_id")
        if isinstance(configured, str):
            configured = parse_id(configured) or configured
        follows_native_copy = identity.agent_id is not None and (
            native_role_copy_source(project, identity.id, identity.agent_id) is not None
        )
        if isinstance(configured, str):
            if follows_native_copy:
                # An automatic copy moves to the project's named default.
                # identity_session_settings has loaded that default already when the copy
                # itself did not resolve.
                named_copy_id = role_agent_id(
                    current_workspace_id(), project.id, identity.id, configured
                )
                if agent is not None and agent.id == configured:
                    project_agents[configured] = agent
                elif configured not in project_agents:
                    project_agents[configured] = default_role_agent(factory, project)
                default = project_agents[configured]
                if default is not None and not usable_by_identities(default, project):
                    default = None
                if default is not None:
                    # Run the default by reference until the start claims the role's copy of it.
                    fields["agent_id"] = default.id
                    agent = default
                    claim = _CopyClaim(default, named_copy_id)
        elif identity.agent_id is None or follows_native_copy:
            host_native = host_native_agent(identity, keep_on_miss=identity.agent_id is not None)
            loaded_copy = agent if agent is not None and agent.id == identity.agent_id else None
            effective = (
                host_native
                if identity.agent_id is None
                else effective_native_copy(
                    project, identity.id, identity.agent_id, host_native, loaded_copy
                )
            )
            if effective is not None and effective is not loaded_copy:
                # Only native wrappers have recognizable automatic copy IDs. A custom
                # deployment default stays inherited so it can follow the next host.
                fields["agent_id"] = effective.id
                agent = effective
                if native_coding_agent_for_agent_name(effective.name) is not None:
                    claim = _CopyClaim(
                        effective, native_copy_id(project.id, identity.id, effective.name)
                    )
        if not (fields.get("agent_id") or project.config.get("agent_id")):
            # A chosen agent that is gone or unusable, with no project default to fall back on.
            raise OmnigentError(
                f"Choose an agent for the {identity.name}",
                code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
            )
        return _RoleSettings(
            replace(start, fields=fields, project_agents=project_agents), agent, claim
        )

    from omnigent.planes.inprocess import InProcessRoleSessions, LocalManagedRoleSessionRequest

    role_sessions = request.app.state.role_sessions
    local = isinstance(role_sessions, InProcessRoleSessions)

    def resumable(session: Conversation, role_id: str) -> bool:
        return (
            not session.archived
            and not is_session_closed(session.labels, session.title, conversation_id=session.id)
            and session.project_id == project.id
            and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == role_id
            and not (
                local
                and session.host_id is None
                and session.runner_id is None
                and session.labels.get(STARTUP_LABEL) == "failed"
                and STARTUP_SETTLED_BY_LABEL not in session.labels
            )
        )

    def resolve_settings(prepared: IdentityStart | None = None) -> _RoleSettings | None:
        existing = (
            factory._sessions.get_conversation(snapshot.active_session_id)
            if factory._sessions is not None and snapshot.active_session_id is not None
            else None
        )
        if existing is not None and resumable(existing, snapshot.id):
            return None
        settings = settings_for(snapshot, validate_own_agent=True, prepared=prepared)
        if settings.agent is not None:
            require_agent_keeps_approval(factory, settings.agent, snapshot.name)
        return with_router_profile(snapshot.id, settings)

    @functools.cache
    def router_profile_id(role_id: str, provider: str | None) -> str | None:
        """The router profile *role_id*'s new sandbox asks for, decided once per start
        so a copy-claim round reuses it."""
        catalog = getattr(request.app.state, "sandbox_profiles", None)
        if catalog is None:
            return None
        choice = catalog.router_profile(provider)
        if choice is None or project_router() != role_id:
            return None
        provider_name, profile_id = choice
        offered = catalog.offers(profile_id, provider_name, user_id=caller.principal_id)
        return profile_id if offered else None

    def with_router_profile(role_id: str, settings: _RoleSettings) -> _RoleSettings:
        """Ask for the provider's router profile when the router starts a sandbox the
        owner may run it on; every other start takes the provider's default."""
        fields = settings.start.fields
        if fields.get("host_type") != "managed":
            return settings
        profile_id = router_profile_id(role_id, fields.get("sandbox_provider"))
        if profile_id is None:
            return settings
        start = replace(settings.start, fields={**fields, "sandbox_profile_id": profile_id})
        return settings._replace(start=start)

    def claim_role_copy(identity: ProjectIdentity, claim: _CopyClaim) -> ProjectIdentity | None:
        """Give the role its copy of *claim*'s source, or ``None`` when no copy is made.

        The copy is made outside the role's row lock, and the claim writes only if the
        role still runs what this snapshot read, so an agent the owner chose meanwhile
        stands. The start goes on from the role as stored now, so the claim itself is
        never a CONFLICT.
        """
        try:
            copy = mint_role_copy(factory, project, claim.source, claim.copy_id)
            if copy is None:
                return None
            return factory.identities.claim_role_agent(
                project.id,
                identity.id,
                expected_agent_id=identity.agent_id,
                agent_id=copy.id,
            )
        except Exception:
            _logger.warning("Could not claim the role's copy of a default", exc_info=True)
            return None

    # Artifact reads can block on remote storage. Only database revalidation belongs
    # inside the start snapshot transaction, after the selected artifact has been checked.
    validated = await asyncio.to_thread(resolve_settings)
    copy_failed = False
    for _ in range(_ROLE_COPY_CLAIM_ROUNDS):
        if validated is None or validated.claim is None:
            break
        # Each claimed snapshot is refreshed before the prepare check, so it names the copy.
        claimed = await asyncio.to_thread(claim_role_copy, snapshot, validated.claim)
        if claimed is None:
            copy_failed = True
            break
        snapshot = claimed
        validated = await asyncio.to_thread(resolve_settings, validated.start)
    if validated is not None and validated.claim is not None and not copy_failed:
        # The host moved while copies were made, and each round's claim left another to make.
        raise OmnigentError(
            "The role's host changed while its agent was being copied; retry",
            code=ErrorCode.CONFLICT,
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
            factory._sessions.get_conversation(identity.active_session_id)
            if factory._sessions is not None and identity.active_session_id is not None
            else None
        )
        if existing is not None and resumable(existing, identity.id):
            return identity.active_session_id, RoleSessionReply(
                session_id=existing.id, joined=True
            )
        if factory._project_store is not None:
            current = factory._project_store.get(project.id, user_id=project.user_id)
            if current is None or current.config != project.config:
                raise OmnigentError("The project settings changed; retry", code=ErrorCode.CONFLICT)
        agent = settings_for(identity, prepared=validated.start if validated else None).agent
        if (
            validated is None
            or identity.agent_id != snapshot.agent_id
            or identity.session_overrides != snapshot.session_overrides
            or _agent_launch_settings(agent) != _agent_launch_settings(validated.agent)
        ):
            raise OmnigentError("The role settings changed; retry", code=ErrorCode.CONFLICT)
        fields = dict(validated.start.fields)
        managed = fields.get("host_type") == "managed"
        placement = () if managed else ("workspace", "git")
        for field in ("agent_id", *placement):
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
                generated_worktree="git" in fields
                and with_project_defaults(identity.session_overrides, project.config).get(
                    "use_worktree"
                )
                is True,
            ),
            user_id=caller.principal_id,
            title=identity.name,
            fields=fields,
            identity_source=caller.source_session_id,
            stopped_session_id=expected
            if fields.get("host_type") == "managed"
            and existing is not None
            and existing.archived
            and existing.host_id
            and existing.labels.get(ROLE_LAUNCH_WITHDRAWN_LABEL_KEY) != "1"
            and existing.project_id == project.id
            and existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity.id
            else None,
            authority=RoleSessionAuthority.capture(),
            caller_slice_keyed=managed and routed_slice_key(request) is not None,
            client_surface=client_surface,
            browser_agent_tools=browser_labels.get(BROWSER_AGENT_TOOLS_LABEL),
            started_by=started_by,
            starter_authority=starter_authority,
        )

    attempt["session_id"] = snapshot.active_session_id
    # Captured now: a late finisher reports after the attempt has returned.
    trigger = attempt.get("_trigger", "automatic")
    expected, create_request = await asyncio.to_thread(
        factory.identities.prepare_session_start, project.id, identity_id, prepare
    )
    candidate: str | None = None
    if isinstance(create_request, RoleSessionReply):
        await require_starter_access()
        started = await _ready_role_session(factory, project.id, snapshot.id, create_request)
        if (
            not isinstance(request.app.state.role_sessions, HttpRoleSessions)
            and factory._sessions is not None
        ):
            session = await asyncio.to_thread(
                factory._sessions.get_conversation, started.session_id
            )
            if session is not None and session.host_id is not None:
                from omnigent.planes.inprocess import ensure_role_session_runner

                await ensure_role_session_runner(
                    request, session, factory._sessions, snapshot.name
                )
    else:
        await require_starter_access()
        if local and create_request.fields.get("host_type") == "managed":
            create_request = LocalManagedRoleSessionRequest(
                **dict(create_request), expected_session_id=expected
            )
        authority = create_request.authority
        key = (
            create_request.workspace_id,
            create_request.project_id,
            create_request.identity_id,
            create_request.user_id,
            authority.generation if authority else None,
            create_request.start_key,
        )
        # A retry joining an earlier attempt's late start shares that start's one report.
        joining = attempt["_report"] = factory.role_start_report(key)
        pending = asyncio.create_task(role_sessions.create(create_request))

        async def finish_pending() -> None:
            remote = isinstance(role_sessions, HttpRoleSessions)
            attempts = 0
            while True:
                try:
                    ready = await pending
                    break
                except OmnigentError as exc:
                    if not remote or exc.code != ErrorCode.RUNNER_UNAVAILABLE:
                        raise
                    # Retry only this key; an HTTP reply can no longer prove private creation.
                    # Back off so an unavailable plane sees a few attempts, not one a second.
                    attempts += 1
                    await asyncio.sleep(
                        retry_delay(
                            attempts,
                            base_seconds=_PENDING_RETRY_BASE_S,
                            max_seconds=_PENDING_RETRY_MAX_S,
                        )
                    )
                    try:
                        ready = await role_sessions.create(create_request, recovering=True)
                        break
                    except OmnigentError as retry:
                        if retry.code != ErrorCode.RUNNER_UNAVAILABLE:
                            raise
            if remote:
                ready = ready.model_copy(update={"joined": True})
            candidate = ready.session_id
            ready = await _adopt_role_session(
                factory, role_sessions, project.id, snapshot.id, expected, ready
            )
            if factory.claim_role_start_report(factory.role_start_report(key), succeeded=True):
                factory.record_identity_session_started(
                    project_id=project.id,
                    user_id=None if caller.source_session_id else caller.user_id,
                    identity_id=snapshot.id,
                    session_id=ready.session_id,
                    # Losing the bind returns another attempt's session, which this one joined.
                    created=ready.session_id == candidate and ready.session_id != expected,
                    trigger=trigger,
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
            late = factory.finish_role_start(key, finish_pending, trigger=trigger, report=joining)
            if late != "finishing":
                pending.cancel()
            if late != "unavailable":
                # This attempt's or an earlier attempt's finisher reports the outcome.
                attempt["deferred"] = True
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise OmnigentError(
                "The role session is still starting; retry the request",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
        attempt["session_id"] = candidate = started.session_id

        async def adopt_and_report(reply: RoleSessionReply) -> RoleSessionReply:
            with _identity_session_attempt(
                factory, caller, identity_id, trigger=trigger, session_id=candidate
            ) as adoption:
                adoption["_report"] = joining
                adopted = await _adopt_role_session(
                    factory, role_sessions, project.id, snapshot.id, expected, reply
                )
                adoption["session_id"] = adopted.session_id
                adoption["_resumed"] = (
                    adopted.session_id == expected or adopted.session_id != candidate
                )
                if not factory.claim_role_start_report(joining, succeeded=True):
                    adoption["deferred"] = True
            return adopted

        from omnigent.planes.inprocess import finish_role_adoption

        # Adoption outlives a cancelled request, so it reports its own outcome.
        attempt["deferred"] = True
        started = await finish_role_adoption(candidate, adopt_and_report(started))
    # A resume returns the bound session or another attempt's; a split plane's join can be new.
    attempt["_resumed"] = started.session_id == expected or (
        candidate is not None and started.session_id != candidate
    )
    result = {
        "object": "project.identity.session",
        "identity_id": api_identity_id(snapshot.id),
        "session_id": started.session_id,
        "created": not started.joined,
    }
    if snapshot.active_session_id and snapshot.active_session_id != started.session_id:
        result["previous_session_id"] = snapshot.active_session_id
        result["session_notice"] = (
            "Started a new session because the previous session is no longer resumable."
        )
    return result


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

        The owner may start any identity in person, and Managers may start the Lead; on a
        verified team's project they may start any identity. The owner's verified agents in
        the project may start any identity but the Lead.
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
        with _identity_session_attempt(
            factory, caller, identity_id, trigger="manual", stop=True
        ) as attempt:
            return await _stop_lead_session(request, factory, caller, identity_id, attempt)

    async def _stop_lead_session(
        request: Request,
        factory: FactoryRuntime,
        caller: FactoryCaller,
        identity_id: str,
        attempt: dict[str, Any],
    ) -> dict[str, Any]:
        if identity_key(identity_id) != LEAD_IDENTITY_UUID or not manager_in_person(caller):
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
        attempt["session_id"] = session.id if session else None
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

                async def require_same_session() -> None:
                    if not caller.is_owner:
                        level = await asyncio.to_thread(
                            factory.project_level, caller.project, caller.user_id
                        )
                        if level is None or level < LEVEL_MANAGE:
                            raise OmnigentError(
                                "Only the project owner or a Manager can stop the Lead in person",
                                code=ErrorCode.FORBIDDEN,
                            )
                    current = await asyncio.to_thread(
                        conversations.get_conversation,
                        session.id,
                        label_keys=(PROJECT_IDENTITY_LABEL_KEY,),
                    )
                    if current is None or (
                        current.project_id != caller.project.id
                        or current.labels.get(PROJECT_IDENTITY_LABEL_KEY) != identity.id
                        or current.host_id != session.host_id
                        or current.runner_id != session.runner_id
                    ):
                        raise OmnigentError(
                            "The role session changed; retry", code=ErrorCode.CONFLICT
                        )

                stop = getattr(request.app.state, "role_session_stop", None)
                if stop is None:
                    raise OmnigentError(
                        "Session stopping is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
                    )
                await stop(
                    request,
                    session.id,
                    caller.project.user_id,
                    before_stop=require_same_session,
                )
                stopped = True
        return {
            "object": "project.identity.session",
            "session_id": session.id if session else None,
            "stopped": stopped,
        }

    return router
