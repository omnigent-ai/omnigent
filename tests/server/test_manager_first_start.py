"""A Slack manager watcher's first start on a managed sandbox, through the real fire path."""

from __future__ import annotations

import time
from typing import Any

import pytest

from omnigent.factory.beta import slack_link
from omnigent.server.managed_hosts import ManagedLaunchTracker
from omnigent.server.scheduled.fire import FireDeps, build_on_fire
from tests.server.scheduled.test_fire import FakeStartupInputs, _drain, _drain_managed_launches
from tests.server.test_factory_beta_slack_link import (  # noqa: F401 - the make fixture
    _features,
    _manager,
    make,
)


async def _fire_on_sandbox(app: Any, task: Any, *, fake: Any, startup: Any) -> Any:
    """Fire *task* once through the real scheduler callback, with a fake sandbox provider."""
    from tests.server.test_managed_hosts import _injected_config

    state = app.state
    runtime = state.factory
    deps = FireDeps(
        scheduled_task_store=state.scheduled_task_store,
        agent_store=state.agent_store,
        conversation_store=runtime.conversation_store,
        permission_store=state.permission_store,
        host_store=state.host_store,
        host_registry=state.host_registry,
        runner_router=state.runner_router,
        agent_cache=runtime.agent_cache,
        artifact_store=runtime.artifact_store,
        file_store=runtime.file_store,
        project_store=runtime._project_store,
        app_state=state,
        sandbox_config=_injected_config(fake),
        managed_launches=ManagedLaunchTracker(),
        startup_inputs=startup,
    )
    await build_on_fire(deps)(task.workspace_id, task.id)
    await _drain()
    await _drain_managed_launches()
    return state.scheduled_task_store.list_runs(task.id)[0][0]


async def _sandbox_first_start_watcher(make: Any) -> tuple[Any, Any, Any]:  # noqa: F811
    """A connected Slack watcher, turned into a sandbox first start: no session, marker set."""
    app, _client, project, binding, original = await _manager(make)
    tasks = app.state.scheduled_task_store
    tasks.update(
        original.id,
        execution_target="managed_sandbox",
        host_id=None,
        workspace=None,
        session_id=None,
    )
    app.state.factory.beta.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding["id"],
        {"manager_initializing": original.id},
        claim_kind=slack_link.CLAIM_KIND,
    )
    tasks.configure_dispatch(True)
    assert tasks.initialize_next_run_at(tasks.get(original.id), int(time.time()))
    return app, project, tasks.get(original.id)


@pytest.mark.asyncio
async def test_flag_off_a_sandbox_watcher_without_a_session_is_paused(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flag off: a session-less sandbox watcher is refused and paused, as before this change."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, _project, task = await _sandbox_first_start_watcher(make)
    _features(app, "factory")
    launched: list[str] = []

    async def launch(**kwargs: Any) -> None:
        launched.append(kwargs["session_id"])

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    run = await _fire_on_sandbox(
        app, task, fake=FakeSandboxLauncher(), startup=FakeStartupInputs()
    )
    assert (run.status, run.error_code) == ("skipped", "factory_slack_binding_unavailable")
    assert app.state.scheduled_task_store.get(task.id).state == "paused"
    assert launched == []
