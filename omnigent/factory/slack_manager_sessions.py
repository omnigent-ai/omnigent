"""Session-plane adapters for Factory Slack manager placement and preparation."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from omnigent.entities import Conversation, Project, ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.slack_trigger import ManagerPlacement, PreparedManagerSession
from omnigent.server.routes.scheduled_task_permissions import scheduled_task_owner_id

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.team import FactoryTeam
    from omnigent.server.scheduled.fire import FireDeps


def configure_slack_managers(runtime: FactoryRuntime, state: Any) -> None:
    """Wire lazy session-side capabilities; registration opens no store and runs no query."""
    # Scheduling runs on the session plane.
    runtime.slack_manager_tasks = lambda: getattr(state, "scheduled_task_store", None)

    def history_purged() -> bool:
        """Whether a persistent scheduler was configured and started here.

        It may not be purging at this moment, but a deleted task's history stays stored
        until a later pass, here or on another replica, purges it; it's never lost.
        """
        from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler

        return isinstance(
            getattr(state, "scheduled_task_scheduler", None), PersistentTaskScheduler
        )

    runtime.slack_manager_history_purged = history_purged
    runtime.slack_manager_permissions = state.permission_store

    def manager_session_problem(
        task: ScheduledTask, source: Conversation
    ) -> tuple[str, str] | None:
        from omnigent.server.scheduled.fire import check_continued_session

        return check_continued_session(
            task, source, host_store=state.host_store, permission_store=state.permission_store
        )

    runtime.slack_manager_session_problem = manager_session_problem

    def manager_session_deps() -> FireDeps:
        from omnigent.server.scheduled.fire import FireDeps

        return FireDeps(
            scheduled_task_store=state.scheduled_task_store,
            agent_store=runtime.agent_store,
            conversation_store=runtime.conversation_store,
            permission_store=runtime.slack_manager_permissions,
            host_store=state.host_store,
            host_registry=state.host_registry,
            runner_router=state.runner_router,
            agent_cache=runtime.agent_cache,
            artifact_store=runtime.artifact_store,
            file_store=runtime.file_store,
            app_state=state,
            project_store=runtime._project_store,
            sandbox_config=state.sandbox_config,
        )

    async def check_manager_host(
        owner: str | None,
        host_id: str | None,
        project_id: str,
        execution_target: str,
        *,
        team: FactoryTeam | None,
    ) -> ManagerPlacement | None:
        return await check_private_manager_host(
            manager_session_deps(),
            owner,
            host_id,
            project_id=project_id,
            execution_target=execution_target,
            team=team,
        )

    runtime.slack_manager_check_host = check_manager_host

    def create_manager_session(task: ScheduledTask, project: Project) -> PreparedManagerSession:
        from omnigent.server.scheduled.fire import _discard_session

        deps = manager_session_deps()
        loop = runtime.slack_manager_loop
        try:
            caller_loop = asyncio.get_running_loop()
        except RuntimeError:
            caller_loop = None
        if loop is None or not loop.is_running() or loop is caller_loop:
            raise RuntimeError("Manager preparation requires a worker and the server loop")
        conv = asyncio.run_coroutine_threadsafe(
            prepare_private_manager_session(deps, task, project), loop
        ).result()

        def discard() -> None:
            asyncio.run_coroutine_threadsafe(_discard_session(deps, conv), loop).result()

        return PreparedManagerSession(conv.id, discard, host_id=conv.host_id)

    runtime.slack_manager_create_session = create_manager_session

    def teardown_manager_sandbox(task: ScheduledTask) -> None:
        """Terminate a watcher's sandbox from a worker thread, on the server loop."""
        from omnigent.server.scheduled.fire import terminate_watcher_sandbox

        deps = manager_session_deps()
        loop = runtime.slack_manager_loop
        try:
            caller_loop = asyncio.get_running_loop()
        except RuntimeError:
            caller_loop = None
        if loop is None or not loop.is_running() or loop is caller_loop:
            raise RuntimeError("Manager cleanup requires a worker and the server loop")
        asyncio.run_coroutine_threadsafe(terminate_watcher_sandbox(deps, task), loop).result()

    runtime.slack_manager_teardown = teardown_manager_sandbox


async def check_private_manager_host(
    deps: FireDeps,
    owner: str | None,
    host_id: str | None = None,
    *,
    project_id: str | None = None,
    execution_target: str = "connected_host",
    team: FactoryTeam | None,
) -> ManagerPlacement | None:
    """Keep a valid pin or place a manager beside its Lead, using point reads only.

    A project's verified *team*, as its caller read it, places the manager only on its team
    host, never on a host of the owner's own; any other project uses the owner's own.
    """
    from omnigent.db.account_authority import account_generation
    from omnigent.factory.beta.connection_rules import connection_owner
    from omnigent.factory.team import is_team_host
    from omnigent.server.routes._host_launch import _deployment_is_sharded
    from omnigent.server.scheduled import fire as _fire
    from omnigent.stores.host_store import host_is_live

    factory = getattr(deps.app_state, "factory", None)
    if factory is None or project_id is None:
        raise OmnigentError("This server can't place the manager", code=ErrorCode.CONFLICT)
    project = await asyncio.to_thread(factory.project, project_id, refresh_gate=False)
    if project is None or scheduled_task_owner_id(
        connection_owner(project).id
    ) != scheduled_task_owner_id(owner):
        raise OmnigentError("This server can't place the manager", code=ErrorCode.CONFLICT)
    lead = await asyncio.to_thread(factory.live_router_session, project)
    lead_host = (
        await asyncio.to_thread(deps.host_store.get_host, lead.host_id)
        if lead is not None and lead.host_id is not None and deps.host_store is not None
        else None
    )
    # Check the Lead even when keeping a valid pin: preparation cannot safely
    # attach a sandbox continuation, and must not disturb the working manager.
    if (
        lead_host is not None
        and lead_host.sandbox_provider is not None
        # A team's verified host is its project's lasting host, placed like any other.
        and not (team is not None and is_team_host(team, lead_host.host_id, lead_host.user_id))
    ):
        if team is not None:
            # A sandbox runs as the owner, and a team project's manager never does.
            raise OmnigentError(
                "The Lead runs on a host other than the team's", code=ErrorCode.CONFLICT
            )
        # The marked watcher's first fire provisions a sandbox for this Lead.
        return ManagerPlacement(
            execution_target="managed_sandbox", configured_harnesses=lead_host.configured_harnesses
        )
    if execution_target == "managed_sandbox":
        raise OmnigentError(
            "The watcher can't run in a managed sandbox yet", code=ErrorCode.CONFLICT
        )
    from_lead = host_id is None
    if from_lead:
        if lead is None or lead.host_id is None:
            return None
        host_id = lead.host_id
    assert host_id is not None
    try:
        generation = account_generation(owner) if owner is not None else None
        if lead is not None and host_id == lead.host_id:
            host = _fire._require_pinned_host(lead_host, owner, generation, host_id, team=team)
        else:
            host = await _fire._authorize_pinned_host(deps, owner, generation, host_id, team=team)
    except _fire._CannotLaunchScheduledFire as error:
        if not from_lead and error.error_code in {
            "host_not_found",
            "host_not_owned",
            "host_authority_revoked",
            "existing_sandbox_not_allowed",
        }:
            # An invalid old pin cannot be kept. Resolve the Lead once, with
            # the same authorization, rather than discovering other hosts.
            return await check_private_manager_host(deps, owner, project_id=project_id, team=team)
        if from_lead and error.error_code == "host_not_owned":
            where = "a host you don't own" if team is None else "a host other than the team's"
            raise OmnigentError(f"The Lead runs on {where}", code=ErrorCode.CONFLICT) from error
        raise OmnigentError(str(error), code=ErrorCode.CONFLICT) from error
    if deps.host_registry is not None and deps.host_registry.get(host_id) is not None:
        return ManagerPlacement(host_id=host_id, configured_harnesses=host.configured_harnesses)
    if _deployment_is_sharded() and host_is_live(host):
        raise WrongReplicaError("The Lead's host is connected to another replica", host_id=host_id)
    raise OmnigentError(
        "The Lead's host is offline; reconnect it and try again", code=ErrorCode.CONFLICT
    )


async def prepare_private_manager_session(
    deps: FireDeps, task: ScheduledTask, project: Project
) -> Conversation:
    """Prepare an owner-only continuation for trusted Factory wiring, ignoring public defaults."""
    from omnigent.factory.managed_tasks import target_provider, watcher_target
    from omnigent.factory.slack_trigger import ManagerHostUnavailableError
    from omnigent.server.scheduled import fire as _fire

    target = watcher_target(task.prompt)
    if target is None or target.project_id != project.id or task.session_mode != "continue":
        raise OmnigentError("A watcher continuation is required", code=ErrorCode.CONFLICT)
    if task.execution_target == "connected_host" and task.host_id is None:
        # Only Repair pins a watcher to the Lead's host; a later fire fails the same way.
        name = target_provider(target).name
        raise OmnigentError(
            f"Start the Lead, then Repair the {name} manager.", code=ErrorCode.CONFLICT
        )
    try:
        pinned = None
        if task.execution_target == "connected_host" and task.host_id is not None:
            # One authorization serves the whole preparation.
            pinned = await _fire._authorize_task_host(deps, task, task.host_id)
        task = await _fire._resolve_effective_task(deps, task, pinned)
        agent = await _fire._validate_fire_session_inputs(
            deps, task, validate_workspace=task.execution_target == "connected_host", pinned=pinned
        )
        if isinstance(agent, tuple):
            raise OmnigentError(agent[0], code=agent[1])
        conv = await _fire._create_session(
            deps,
            task,
            labels=_fire._session_labels(task),
            workflow=None,
            # Date placeholders in the session name render at this start, like a Run now.
            scheduled_at=int(time.time()),
            manager_project=project,
            manager_project_active=True,
            agent=agent,
        )
    except _fire._CannotLaunchScheduledFire as error:
        if error.error_code in ("no_online_host", "host_registry_unavailable", "host_offline"):
            raise ManagerHostUnavailableError() from error
        code = (
            ErrorCode.INVALID_INPUT
            if error.error_code == "worktree_create_failed"
            else ErrorCode.CONFLICT
        )
        raise OmnigentError(str(error), code=code) from error
    try:
        await _fire._grant_owner(deps, task, conv.id)
    except BaseException:
        await _fire._discard_session(deps, conv)
        raise
    return conv
