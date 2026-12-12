"""Session-plane adapters for Factory Slack manager placement and preparation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from omnigent.entities import Conversation, ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.slack_trigger import ManagerPlacement, PreparedManagerSession
from omnigent.server.routes.scheduled_task_permissions import scheduled_task_owner_id

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.server.scheduled.fire import FireDeps


def configure_slack_managers(runtime: FactoryRuntime, state: Any) -> None:
    """Wire lazy session-side capabilities; registration opens no store and runs no query."""
    # Scheduling runs on the session plane.
    runtime.slack_manager_tasks = lambda: getattr(state, "scheduled_task_store", None)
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
        owner: str | None, host_id: str | None, project_id: str, execution_target: str
    ) -> ManagerPlacement | None:
        return await check_private_manager_host(
            manager_session_deps(),
            owner,
            host_id,
            project_id=project_id,
            execution_target=execution_target,
        )

    runtime.slack_manager_check_host = check_manager_host

    def create_manager_session(
        task: ScheduledTask, labels: dict[str, str]
    ) -> PreparedManagerSession:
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
            prepare_private_manager_session(deps, task, labels), loop
        ).result()

        def discard() -> None:
            if not asyncio.run_coroutine_threadsafe(_discard_session(deps, conv), loop).result():
                raise RuntimeError("the prepared session could not be removed")

        return PreparedManagerSession(conv.id, discard, host_id=conv.host_id)

    runtime.slack_manager_create_session = create_manager_session

    def discard_manager_session(session_id: str) -> None:
        """Remove an unattached replacement's session from a worker thread."""
        from omnigent.server.scheduled.fire import _discard_session

        deps = manager_session_deps()
        loop = runtime.slack_manager_loop
        try:
            caller_loop = asyncio.get_running_loop()
        except RuntimeError:
            caller_loop = None
        if loop is None or not loop.is_running() or loop is caller_loop:
            raise RuntimeError("Manager cleanup requires a worker and the server loop")
        conversations = runtime.conversation_store
        conv = conversations.get_conversation(session_id) if conversations is not None else None
        if conv is None:
            return
        if not asyncio.run_coroutine_threadsafe(_discard_session(deps, conv), loop).result():
            raise RuntimeError("the replacement session could not be removed")

    runtime.slack_manager_discard_session = discard_manager_session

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

    def lazy_start_enabled() -> bool:
        from omnigent.server.feature_flags import Feature

        flags = getattr(state, "feature_flags", None)
        return flags is not None and flags.enabled(Feature.FACTORY_SLACK_MANAGER_LAZY_START)

    runtime.slack_manager_lazy_start = lazy_start_enabled


async def check_private_manager_host(
    deps: FireDeps,
    owner: str | None,
    host_id: str | None = None,
    *,
    project_id: str | None = None,
    execution_target: str = "connected_host",
) -> ManagerPlacement | None:
    """Keep a valid pin or place a manager beside its Lead, using point reads only."""
    from omnigent.db.account_authority import account_generation
    from omnigent.server.routes._host_launch import _deployment_is_sharded
    from omnigent.server.scheduled import fire as _fire
    from omnigent.stores.host_store import host_is_live

    factory = getattr(deps.app_state, "factory", None)
    if factory is None or project_id is None:
        raise OmnigentError("This server can't place the manager", code=ErrorCode.CONFLICT)
    project = await asyncio.to_thread(factory.project, project_id, refresh_gate=False)
    if project is None or scheduled_task_owner_id(project.user_id) != scheduled_task_owner_id(
        owner
    ):
        raise OmnigentError("This server can't place the manager", code=ErrorCode.CONFLICT)
    lead = await asyncio.to_thread(factory.live_router_session, project)
    lead_host = (
        await asyncio.to_thread(deps.host_store.get_host, lead.host_id)
        if lead is not None and lead.host_id is not None and deps.host_store is not None
        else None
    )
    # Check the Lead even when keeping a valid pin: preparation cannot safely
    # attach a sandbox continuation, and must not disturb the working manager.
    if lead_host is not None and lead_host.sandbox_provider is not None:
        lazy_start = factory.slack_manager_lazy_start
        if lazy_start is not None and lazy_start():
            # The marked watcher's first fire provisions a sandbox for this Lead.
            return ManagerPlacement(execution_target="managed_sandbox")
        raise OmnigentError(
            "The Slack manager can't run yet when the Lead runs in a managed sandbox",
            code=ErrorCode.CONFLICT,
        )
    if execution_target == "managed_sandbox":
        raise OmnigentError(
            "The Slack manager can't run in a managed sandbox yet", code=ErrorCode.CONFLICT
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
            host = _fire._require_pinned_host(lead_host, owner, generation, host_id)
        else:
            host = await _fire._authorize_pinned_host(deps, owner, generation, host_id)
    except _fire._CannotLaunchScheduledFire as error:
        if not from_lead and error.error_code in {
            "host_not_found",
            "host_not_owned",
            "host_authority_revoked",
            "existing_sandbox_not_allowed",
        }:
            # An invalid old pin cannot be kept. Resolve the Lead once, with
            # the same authorization, rather than discovering other hosts.
            return await check_private_manager_host(deps, owner, project_id=project_id)
        if from_lead and error.error_code == "host_not_owned":
            raise OmnigentError(
                "The Lead runs on a host you don't own", code=ErrorCode.CONFLICT
            ) from error
        raise OmnigentError(str(error), code=ErrorCode.CONFLICT) from error
    if deps.host_registry is not None and deps.host_registry.get(host_id) is not None:
        return ManagerPlacement(host_id=host_id)
    if _deployment_is_sharded() and host_is_live(host):
        raise WrongReplicaError("The Lead's host is connected to another replica", host_id=host_id)
    raise OmnigentError(
        "The Lead's host is offline; reconnect it and try again", code=ErrorCode.CONFLICT
    )


async def prepare_private_manager_session(
    deps: FireDeps, task: ScheduledTask, labels: dict[str, str]
) -> Conversation:
    """Prepare an owner-only continuation for trusted Factory wiring, ignoring public defaults."""
    from omnigent.factory.slack_trigger import ManagerHostUnavailableError, factory_target
    from omnigent.server.scheduled import fire as _fire

    if factory_target(task.prompt) is None or task.session_mode != "continue":
        raise OmnigentError("A Slack manager continuation is required", code=ErrorCode.CONFLICT)
    if task.execution_target == "connected_host" and task.host_id is None:
        raise OmnigentError("Start the Lead, then Repair the manager", code=ErrorCode.CONFLICT)
    try:
        task = await _fire._resolve_effective_task(deps, task)
        problem = await _fire._validate_fire_session_inputs(
            deps, task, validate_workspace=task.execution_target == "connected_host"
        )
        if problem is not None:
            raise OmnigentError(problem[0], code=problem[1])
        conv = await _fire._create_session(
            deps, task, labels={**_fire._session_labels(task), **labels}, workflow=None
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
