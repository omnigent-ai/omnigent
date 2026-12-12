"""A Slack manager watcher's first start on a managed sandbox, through the real fire path."""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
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


async def _sandbox_first_start_watcher(
    make: Any,  # noqa: F811
) -> tuple[Any, Any, Any, Any]:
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
    return app, project, tasks.get(original.id), binding["id"]


@pytest.mark.asyncio
async def test_flag_off_a_sandbox_watcher_without_a_session_is_paused(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flag off: a session-less sandbox watcher is refused and paused, as before this change."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, _project, task, _binding = await _sandbox_first_start_watcher(make)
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


LAZY_FEATURES = "factory,factory_slack_manager_lazy_start"


@pytest.mark.asyncio
async def test_a_sandbox_first_fire_provisions_and_delivers_the_first_mention(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduction: the first fire provisions the sandbox, records the session, and delivers."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    _features(app, LAZY_FEATURES)
    fake = FakeSandboxLauncher()
    startup = FakeStartupInputs()
    bound: list[str] = []

    async def launch(**kwargs: Any) -> None:
        host = app.state.host_store.register_managed_host(
            host_id=uuid.uuid4().hex,
            name="first-start",
            user_id=task.user_id,
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=fake.provider,
            sandbox_id="sb-first-start",
        )
        app.state.factory.conversation_store.set_host_id(
            kwargs["session_id"], host.host_id, workspace="/home/u"
        )
        bound.append(kwargs["session_id"])

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    run = await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    current = app.state.scheduled_task_store.get(task.id)
    assert current.state == "active"
    assert current.session_id is not None
    assert bound == [current.session_id]
    assert [item["session_id"] for item in startup.enqueued] == [current.session_id]
    assert run.status != "skipped", run.error


@pytest.mark.asyncio
async def test_a_watcher_without_the_marker_is_refused_even_with_the_flag_on(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the marked watcher may start without a session; an unmarked one pauses."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, project, task, binding_id = await _sandbox_first_start_watcher(make)
    app.state.factory.beta.update_claim_metadata(
        project,
        slack_link.BINDING_KIND,
        binding_id,
        {"manager_initializing": None},
        claim_kind=slack_link.CLAIM_KIND,
    )
    _features(app, LAZY_FEATURES)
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


@pytest.mark.asyncio
async def test_owner_only_with_default_public_on_then_the_next_fire_uses_the_session(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default-public ON: one owner grant and no public grant; the next fire continues it."""
    from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_PUBLIC
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    app.state.default_public_sessions = lambda: "all"
    _features(app, LAZY_FEATURES)
    fake = FakeSandboxLauncher()
    startup = FakeStartupInputs()
    launched: list[str] = []

    async def launch(**kwargs: Any) -> None:
        host = app.state.host_store.register_managed_host(
            host_id=uuid.uuid4().hex,
            name="owner-only",
            user_id=task.user_id,
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=fake.provider,
            sandbox_id=f"sb-{len(launched)}",
        )
        app.state.factory.conversation_store.set_host_id(
            kwargs["session_id"], host.host_id, workspace="/home/u"
        )
        launched.append(kwargs["session_id"])

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    session_id = app.state.scheduled_task_store.get(task.id).session_id
    permissions = app.state.permission_store
    assert permissions.get(RESERVED_USER_PUBLIC, session_id) is None
    assert permissions.get(task.user_id, session_id).level == LEVEL_OWNER

    await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    assert app.state.scheduled_task_store.get(task.id).session_id == session_id
    assert len(launched) == 1


@pytest.mark.asyncio
async def test_failed_first_starts_retry_fresh_then_the_third_ends_needs_repair(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each failed launch drops its sandbox; the third attempt's failure leaves none behind."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, project, task, binding_id = await _sandbox_first_start_watcher(make)
    _features(app, LAZY_FEATURES)
    fake = FakeSandboxLauncher()
    startup = FakeStartupInputs()
    attempts: list[str] = []

    async def launch(**kwargs: Any) -> None:
        attempts.append(kwargs["session_id"])
        app.state.host_store.register_managed_host(
            host_id=kwargs["host_id"] if kwargs.get("host_id") else uuid.uuid4().hex,
            name="failing",
            user_id=task.user_id,
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=fake.provider,
            sandbox_id=f"sb-attempt-{len(attempts)}",
        )
        raise RuntimeError("the sandbox image failed to start")

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    for _ in range(3):
        await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    assert len(attempts) == 3
    current = app.state.scheduled_task_store.get(task.id)
    assert current.state == "paused"
    failures = [
        run
        for run in app.state.scheduled_task_store.list_runs(task.id)[0]
        if run.status == "failed"
    ]
    assert len(failures) == 3
    # Nothing is left provisioned for the watcher once the last attempt failed.
    assert fake.terminated == [f"sb-attempt-{n}" for n in (1, 2, 3)]
    from omnigent.factory.beta.slack_manager import manager_state

    binding = {"id": binding_id, "manager_task_id": task.id, "channel_id": "C0FIRSTSTART"}
    state = manager_state(app.state.factory, app.state.factory.project(project), binding)
    assert state == "needs_repair"
    assert binding["manager_reason"].startswith("The Slack manager's sandbox didn't start: ")


@pytest.mark.asyncio
async def test_a_sandbox_lead_link_saves_an_active_marked_watcher_and_it_delivers(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduction from Link: a sandbox Lead's Link saves the watcher; its first fire delivers."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.test_factory_beta_slack_link import _link, _mount_automations

    app, client, project, _session = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    lead = app.state.factory.live_router_session(app.state.factory.project(project))
    app.state.host_store.bind_sandbox(lead.host_id, provider="fake", sandbox_id="sb-lead")
    app.state.factory.slack_manager_tasks().configure_dispatch(True)
    _features(app, LAZY_FEATURES)

    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    assert linked.json()["manager_state"] == "starting"
    assert linked.json()["manager_reason"].startswith("Starting the Slack manager")
    binding = linked.json()
    tasks = app.state.scheduled_task_store
    task = tasks.get(binding["manager_task_id"])
    assert task.state == "active" and task.session_id is None
    assert task.execution_target == "managed_sandbox"
    stored = app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"])
    assert stored.payload["manager_initializing"] == task.id

    fake = FakeSandboxLauncher()
    startup = FakeStartupInputs()

    async def launch(**kwargs: Any) -> None:
        host = app.state.host_store.register_managed_host(
            host_id=uuid.uuid4().hex,
            name="linked",
            user_id=task.user_id,
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=fake.provider,
            sandbox_id="sb-linked",
        )
        app.state.factory.conversation_store.set_host_id(
            kwargs["session_id"], host.host_id, workspace="/home/u"
        )

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    assert tasks.get(task.id).session_id is not None
    assert [item["session_id"] for item in startup.enqueued] == [tasks.get(task.id).session_id]


@pytest.mark.asyncio
async def test_two_overlapping_claims_make_one_session_and_one_sandbox(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler's claim is single-flight: an overlapping claim gets no run, one launch."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    _features(app, LAZY_FEATURES)
    tasks = app.state.scheduled_task_store
    due = tasks.get(task.id)
    first = tasks.claim_scheduled_run(
        due,
        now=due.next_run_at,
        next_run_at=due.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    second = tasks.claim_scheduled_run(
        due,
        now=due.next_run_at,
        next_run_at=due.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    assert first is not None and second is None
    fake = FakeSandboxLauncher()
    launched: list[str] = []

    async def launch(**kwargs: Any) -> None:
        launched.append(kwargs["session_id"])
        host = app.state.host_store.register_managed_host(
            host_id=uuid.uuid4().hex,
            name="claimed",
            user_id=task.user_id,
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=fake.provider,
            sandbox_id="sb-claimed",
        )
        app.state.factory.conversation_store.set_host_id(
            kwargs["session_id"], host.host_id, workspace="/home/u"
        )

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    assert len(launched) == 1


def test_a_replacement_never_inherits_a_watchers_give_up_reason() -> None:
    """A stored give-up reason names the watcher that failed; a replacement reports none."""
    from omnigent.factory.beta.slack_manager import START_FAILURE_FIELD, _start_failure

    failed = SimpleNamespace(id="task_failed")
    replacement = SimpleNamespace(id="task_replacement")
    payload = {START_FAILURE_FIELD: {"task_id": failed.id, "reason": "boom"}}
    assert _start_failure(payload, failed) == "boom"
    assert _start_failure(payload, replacement) is None
