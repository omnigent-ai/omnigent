"""A Slack manager watcher's first start on a managed sandbox, through the real fire path."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.factory.beta import slack_link
from omnigent.server.managed_hosts import ManagedLaunchTracker
from omnigent.server.scheduled.fire import FireDeps, build_on_fire
from omnigent.server.scheduled.schedule import continued_sandbox_host_id
from tests.server.scheduled.test_fire import FakeStartupInputs, _drain, _drain_managed_launches
from tests.server.test_factory_beta_slack_link import (  # noqa: F401 - the make fixture
    _features,
    _link,
    _links,
    _manager,
    _mount_automations,
    make,
)


def _deps_for_app(app: Any, *, fake: Any, startup: Any) -> FireDeps:
    """The fire dependencies of a test server, with a fake sandbox provider."""
    from tests.server.test_managed_hosts import _injected_config

    state = app.state
    runtime = state.factory
    return FireDeps(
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


async def _poll_sandbox(app: Any, task: Any, *, fake: Any, startup: Any) -> None:
    """Deliver one fire of *task* through the real scheduler callback, not waiting on launches."""
    await build_on_fire(_deps_for_app(app, fake=fake, startup=startup))(task.workspace_id, task.id)
    await _drain()


async def _fire_on_sandbox(app: Any, task: Any, *, fake: Any, startup: Any) -> Any:
    """Fire *task* once through the real scheduler callback, with a fake sandbox provider."""
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    await _drain_managed_launches()
    runs = app.state.scheduled_task_store.list_runs(task.id)[0]
    return runs[0] if runs else None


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
async def test_factory_off_a_marked_sandbox_watcher_is_skipped_and_starts_nothing(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Factory off: a marked watcher's poll is skipped before any binding read, as on main."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, _project, task, _binding = await _sandbox_first_start_watcher(make)
    _features(app, "-factory")
    launched: list[str] = []

    async def launch(**kwargs: Any) -> None:
        launched.append(kwargs["session_id"])

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    run = await _fire_on_sandbox(
        app, task, fake=FakeSandboxLauncher(), startup=FakeStartupInputs()
    )
    assert (run.status, run.error_code) == ("skipped", "factory_disabled")
    assert app.state.scheduled_task_store.get(task.id).session_id is None
    assert launched == []


@pytest.mark.asyncio
async def test_a_sandbox_first_fire_provisions_and_delivers_the_first_mention(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduction: the first fire provisions the sandbox, records the session, and delivers."""
    from omnigent.server.routes import sessions
    from tests.server.helpers import FakeSandboxLauncher

    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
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
async def test_a_sandbox_watcher_without_the_marker_is_refused(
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
@pytest.mark.parametrize("inputs", ["recorded", "server"])
async def test_failed_first_starts_retry_fresh_then_the_third_ends_needs_repair(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    inputs: str,
) -> None:
    """Each failed launch drops its sandbox; the third attempt's failure leaves none behind.

    The server's own startup inputs write a failure item into each session; that is not a
    sign the session started, so the next poll still starts fresh.
    """
    from omnigent.server.routes import sessions
    from omnigent.server.startup_inputs import session_inputs
    from tests.server.helpers import FakeSandboxLauncher

    app, project, task, binding_id = await _sandbox_first_start_watcher(make)
    fake = FakeSandboxLauncher()
    startup = FakeStartupInputs() if inputs == "recorded" else session_inputs(app)
    assert startup is not None
    attempts: list[str] = []

    async def launch(**kwargs: Any) -> None:
        attempts.append(kwargs["session_id"])
        sandbox_id = f"sb-attempt-{len(attempts)}"
        kwargs["tracker"].get(kwargs["session_id"]).started_sandbox_id = sandbox_id
        app.state.host_store.register_managed_host(
            host_id=kwargs["host_id"] if kwargs.get("host_id") else uuid.uuid4().hex,
            name="failing",
            user_id=task.user_id,
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=fake.provider,
            sandbox_id=sandbox_id,
        )
        raise RuntimeError("the sandbox image failed to start")

    monkeypatch.setattr(sessions, "_run_managed_launch", launch)
    for _ in range(3):
        await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    assert len(attempts) == 3
    if inputs == "server":
        # The last attempt's session is kept for Repair, with the notice its launch wrote.
        written = app.state.factory.conversation_store.list_items(attempts[-1]).data
        assert [(item.type, item.response_id) for item in written] == [
            ("error", "startup_launch_failed")
        ]
    runs = app.state.scheduled_task_store.list_runs(task.id)[0]
    assert "manager_session_missing" not in [run.error_code for run in runs]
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
    assert binding["manager_reason"].endswith("Use Repair to try again.")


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


class _Launches:
    """Stands in for the managed launch: registers a sandbox under the fire's derived host.

    *failures* attempts fail after their sandbox registers. *before_register* and
    *before_bind* park an attempt before its host registers or binds, as a (reached, release)
    pair of events.
    """

    def __init__(
        self,
        app: Any,
        fake: Any,
        *,
        failures: int = 0,
        before_bind: tuple[asyncio.Event, asyncio.Event] | None = None,
        after_bind: tuple[asyncio.Event, asyncio.Event] | None = None,
        before_register: tuple[asyncio.Event, asyncio.Event] | None = None,
    ) -> None:
        self.app, self.fake = app, fake
        self.before_register = before_register
        self.failures, self.before_bind, self.after_bind = failures, before_bind, after_bind
        self.provisioned: list[str] = []

    async def __call__(self, **kwargs: Any) -> None:
        sandbox_id = f"sb-{uuid.uuid4().hex[:8]}"
        self.provisioned.append(sandbox_id)
        kwargs["tracker"].get(kwargs["session_id"]).started_sandbox_id = sandbox_id
        if self.before_register is not None:
            reached, release = self.before_register
            reached.set()
            await asyncio.wait_for(release.wait(), 30)
        host = self.app.state.host_store.register_managed_host(
            host_id=kwargs["host_id"],
            name=f"stub-{sandbox_id}",
            user_id=kwargs["owner"],
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=self.fake.provider,
            sandbox_id=sandbox_id,
        )
        if self.before_bind is not None:
            reached, release = self.before_bind
            reached.set()
            await asyncio.wait_for(release.wait(), 30)
        if len(self.provisioned) <= self.failures:
            raise RuntimeError("the sandbox image failed to start")
        self.app.state.factory.conversation_store.set_host_id(
            kwargs["session_id"], host.host_id, workspace="/home/u"
        )
        if self.after_bind is not None:
            reached, release = self.after_bind
            reached.set()
            await asyncio.wait_for(release.wait(), 30)


def _fake_launcher() -> Any:
    from tests.server.helpers import FakeSandboxLauncher

    return FakeSandboxLauncher()


def _binding_payload(app: Any, project: str, binding_id: str) -> dict[str, Any]:
    return app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding_id).payload


def _sandbox_id_under(app: Any, task: Any) -> str | None:
    host = app.state.host_store.get_host(continued_sandbox_host_id(task.id, task.workspace_id))
    return None if host is None else host.sandbox_id


async def _sandbox_lead(make: Any, fake: Any) -> tuple[Any, Any, str]:  # noqa: F811
    """A project whose Lead runs in a managed sandbox, with Factory on."""
    from tests.server.test_managed_hosts import _injected_config

    app, client, project, _session = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    lead = app.state.factory.live_router_session(app.state.factory.project(project))
    app.state.host_store.bind_sandbox(lead.host_id, provider="fake", sandbox_id="sb-lead")
    app.state.factory.slack_manager_tasks().configure_dispatch(True)
    app.state.sandbox_config = _injected_config(fake)
    return app, client, project


async def _started_watcher(
    app: Any, client: Any, project: str, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], Any]:
    """A sandbox Lead's linked watcher, after its own first start has bound a sandbox."""
    from omnigent.server.routes import sessions

    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    binding = linked.json()
    watcher = app.state.scheduled_task_store.get(binding["manager_task_id"])
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, watcher, fake=fake, startup=FakeStartupInputs())
    return binding, app.state.scheduled_task_store.get(watcher.id)


async def _repair(client: Any, project: str, binding: dict[str, Any]) -> Any:
    return await client.post(f"{_links(project)}/{binding['id']}/repair")


@pytest.mark.asyncio
async def test_factory_off_repair_for_a_sandbox_lead_is_not_found_and_changes_nothing(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Factory off: the Repair route is closed, so the watcher and its sandbox are untouched."""
    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    _features(app, "-factory")
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 404, repaired.text
    _features(app, "factory")
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == watcher.id
    assert app.state.scheduled_task_store.get(watcher.id) == watcher
    assert fake.terminated == []


@pytest.mark.asyncio
async def test_unlink_of_an_active_sandbox_watcher_terminates_its_host_and_not_the_leads(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watcher's own automation sandbox is terminated; the Lead's sandbox is never touched."""
    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    watcher_sandbox = _sandbox_id_under(app, watcher)
    removed = await client.delete(f"{_links(project)}/{binding['id']}")
    assert removed.status_code == 200, removed.text
    assert watcher_sandbox in fake.terminated
    assert "sb-lead" not in fake.terminated


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "factory_after_unlink"),
    [("direct", "factory"), ("claimed", "factory"), ("direct", "-factory")],
)
async def test_unlink_before_a_first_start_registers_leaves_no_sandbox_or_prompt(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    factory_after_unlink: str,
) -> None:
    """Unlink lands while the first start's sandbox has not registered; the late bind is undone."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    binding = linked.json()
    tasks = app.state.scheduled_task_store
    watcher = tasks.get(binding["manager_task_id"])
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, before_register=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    if path == "direct":
        firing = asyncio.create_task(_poll_sandbox(app, watcher, fake=fake, startup=startup))
    else:
        tasks.initialize_next_run_at(watcher, int(time.time()))
        firing = asyncio.create_task(
            _fire_claimed(app, watcher, fake=fake, startup=startup, registration_timeout_s=30)
        )
    await asyncio.wait_for(reached.wait(), 30)
    removed = await asyncio.wait_for(client.delete(f"{_links(project)}/{binding['id']}"), 30)
    assert removed.status_code == 200, removed.text
    # Turning Factory off after the Unlink must not keep the late launch alive.
    _features(app, factory_after_unlink)
    release.set()
    await asyncio.wait_for(firing, 60)
    await _drain_managed_launches()
    current = tasks.get(watcher.id)
    assert current is None or current.state == "deleted"
    assert launches.provisioned and set(launches.provisioned) <= set(fake.terminated)
    assert "running" not in [run.status for run in tasks.list_runs(watcher.id)[0]]
    # A prompt saved for the session is failed with the launch, so none is left to deliver.
    saved = {item["session_id"] for item in startup.enqueued}
    assert saved <= {session_id for session_id, _reason in startup.launch_failures}


@pytest.mark.asyncio
async def test_teardown_refuses_a_host_that_is_not_this_tasks_automation_host(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A watcher whose host belongs to another owner leaves that host running."""
    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    _binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    other_owner = replace(watcher, user_id="someone-else")
    await asyncio.to_thread(app.state.factory.slack_manager_teardown, other_owner)
    assert fake.terminated == []
    assert _sandbox_id_under(app, watcher) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("polls", [2, 12])
async def test_polls_during_a_first_start_make_no_second_attempt(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    polls: int,
) -> None:
    """Polls while a start waits to bind, even more than a page of runs: one launch."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, before_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    tasks = app.state.scheduled_task_store
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    session_id = tasks.get(task.id).session_id
    for _ in range(polls):
        await _poll_sandbox(app, task, fake=fake, startup=startup)
    assert len(launches.provisioned) == 1
    assert tasks.get(task.id).session_id == session_id
    statuses = [run.status for run in tasks.list_runs(task.id)[0]]
    assert statuses.count("skipped") == polls
    assert "failed" not in statuses
    release.set()
    await _drain_managed_launches()
    assert len(launches.provisioned) == 1
    assert tasks.get(task.id).session_id == session_id
    # Only the one attempt that bound delivers its prompt.
    assert [item["session_id"] for item in startup.enqueued] == [session_id]


async def _until_launched(launches: Any, count: int) -> None:
    """Let background launches run until *count* of them have started."""
    while len(launches.provisioned) < count:
        await asyncio.sleep(0.01)


class _SkewedClock:
    """Stands in for the time module in the fire path, reading the real clock shifted forward."""

    def __init__(self, offset_s: float) -> None:
        self.offset_s = offset_s

    def time(self) -> float:
        return time.time() + self.offset_s

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@pytest.mark.asyncio
async def test_a_stale_running_start_stops_blocking_the_next_poll(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start whose run is older than the stale-run age no longer holds the watcher."""
    from omnigent.server.routes import sessions
    from omnigent.server.scheduled import fire as fire_module
    from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, before_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    assert len(launches.provisioned) == 1
    monkeypatch.setattr(fire_module, "time", _SkewedClock(STALE_RUN_MAX_AGE_SECONDS + 60))
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    await asyncio.wait_for(_until_launched(launches, 2), 30)
    assert len(launches.provisioned) == 2
    release.set()
    await _drain_managed_launches()


@pytest.mark.asyncio
async def test_a_start_unsettled_past_its_lease_still_holds_the_next_poll(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A starting run whose lease lapsed, with its launch unsettled, keeps the watcher held."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake, failures=1))
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    tasks = app.state.scheduled_task_store
    task = tasks.get(task.id)
    # Recovery keeps this start open with no live lease while the launch is unsettled.
    tasks.create_run(
        uuid.uuid4().hex, task.id, "starting", int(time.time()), conversation_id=task.session_id
    )
    retry = _Launches(app, fake)
    monkeypatch.setattr(sessions, "_run_managed_launch", retry)
    await _poll_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    await _drain_managed_launches()
    assert retry.provisioned == []


@pytest.mark.asyncio
async def test_a_starting_run_older_than_the_stale_cutoff_no_longer_holds_the_next_poll(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start recovery never settled stops holding the watcher once it ages past the cutoff."""
    from omnigent.server.routes import sessions
    from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake, failures=1))
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    tasks = app.state.scheduled_task_store
    task = tasks.get(task.id)
    stale = int(time.time()) - STALE_RUN_MAX_AGE_SECONDS - 60
    tasks.create_run(uuid.uuid4().hex, task.id, "starting", stale, conversation_id=task.session_id)
    retry = _Launches(app, fake)
    monkeypatch.setattr(sessions, "_run_managed_launch", retry)
    await _poll_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    await _drain_managed_launches()
    assert len(retry.provisioned) == 1


async def _fire_claimed(
    app: Any, task: Any, *, fake: Any, startup: Any, registration_timeout_s: float
) -> None:
    """Fire *task* as the persistent scheduler does: claim its run, then start it."""
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease
    from omnigent.server.scheduled.fire import ClaimedRunExecutor
    from omnigent.server.scheduled.schedule import occurrence_host_id, scheduled_trigger_key

    tasks = app.state.scheduled_task_store
    task = tasks.get(task.id)
    claimed = tasks.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=occurrence_host_id(task, scheduled_trigger_key(task.next_run_at)),
        lease_seconds=120,
    )
    assert claimed is not None
    lease = StartupLease(tasks, claimed, now=time.time, lease_seconds=120)
    deps = _deps_for_app(app, fake=fake, startup=startup)
    await ClaimedRunExecutor(deps, registration_timeout_s=registration_timeout_s).fire(task, lease)


@pytest.mark.asyncio
async def test_three_registration_timeouts_end_in_needs_repair_with_no_live_sandbox(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sandbox that never binds is torn down each time; the third timeout ends the start."""
    from omnigent.factory.beta.slack_manager import manager_state
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, project, task, binding_id = await _sandbox_first_start_watcher(make)
    never = asyncio.Event()
    launches = _Launches(app, fake, before_bind=(asyncio.Event(), never))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    for _ in range(3):
        await _fire_claimed(
            app, task, fake=fake, startup=FakeStartupInputs(), registration_timeout_s=0.2
        )
    assert len(launches.provisioned) == 3
    assert set(launches.provisioned) <= set(fake.terminated)
    assert app.state.scheduled_task_store.get(task.id).state == "paused"
    binding = {"id": binding_id, "manager_task_id": task.id, "channel_id": "C0FIRSTSTART"}
    state = manager_state(app.state.factory, app.state.factory.project(project), binding)
    assert state == "needs_repair"
    assert binding["manager_reason"].startswith("The Slack manager's sandbox didn't start: ")
    assert "did not register within" in binding["manager_reason"]


@pytest.mark.asyncio
async def test_unlink_of_a_connected_host_watcher_makes_no_teardown_call(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a connected host, Unlink never tears anything down."""
    app, client, project, binding, _original = await _manager(make)
    calls: list[Any] = []
    monkeypatch.setattr(app.state.factory, "slack_manager_teardown", calls.append)
    removed = await client.delete(f"{_links(project)}/{binding['id']}")
    assert removed.status_code == 200, removed.text
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["startup_expired", "runner_start_failed"])
async def test_a_third_failure_outside_the_launch_path_still_stops_a_fourth_start(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    ended_by: str,
) -> None:
    """A third attempt ended by recovery or after binding still caps the next poll."""
    from omnigent.factory.beta.slack_manager import manager_state
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, project, task, binding_id = await _sandbox_first_start_watcher(make)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake, failures=2))
    for _ in range(2):
        await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    tasks = app.state.scheduled_task_store
    task = tasks.get(task.id)
    # The third attempt fails where no give-up runs: recovery, or the post-bind runner launch.
    tasks.create_run(
        uuid.uuid4().hex,
        task.id,
        "failed",
        int(time.time()),
        conversation_id=task.session_id,
        finished_at=int(time.time()),
        error="the third start did not finish",
        error_code=ended_by,
    )
    fourth = _Launches(app, fake)
    monkeypatch.setattr(sessions, "_run_managed_launch", fourth)
    await _poll_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    await _drain_managed_launches()
    assert fourth.provisioned == []
    assert tasks.get(task.id).state == "paused"
    skipped = [run for run in tasks.list_runs(task.id)[0] if run.status == "skipped"]
    assert [run.error_code for run in skipped] == ["first_start_attempts_exhausted"]
    assert skipped[0].error.endswith("Use Repair to try again.")
    binding = {"id": binding_id, "manager_task_id": task.id, "channel_id": "C0FIRSTSTART"}
    assert manager_state(app.state.factory, app.state.factory.project(project), binding) == (
        "needs_repair"
    )


@pytest.mark.asyncio
async def test_a_failed_marker_clear_after_the_bind_still_delivers(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound launch succeeds even when clearing the first-start marker fails."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    beta = app.state.factory.beta
    update = beta.update_claim_metadata

    def marker_clear_fails(*args: Any, **kwargs: Any) -> Any:
        if args[3].get("manager_initializing", "kept") is None:
            raise RuntimeError("the database is unavailable")
        return update(*args, **kwargs)

    monkeypatch.setattr(beta, "update_claim_metadata", marker_clear_fails)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    startup = FakeStartupInputs()
    run = await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    current = app.state.scheduled_task_store.get(task.id)
    assert current.session_id is not None and run.status != "failed", run.error
    assert [item["session_id"] for item in startup.enqueued] == [current.session_id]
    assert startup.launch_failures == []
    assert fake.terminated == []


@pytest.mark.asyncio
async def test_factory_turned_off_mid_start_makes_no_beta_reads_when_the_start_binds(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's live Factory gate is checked before the completion path's binding write."""
    from omnigent.server.routes import sessions
    from tests._helpers.statements import recorded_statements

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, before_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    await _poll_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    await asyncio.wait_for(reached.wait(), 30)
    _features(app, "-factory")
    with recorded_statements(engines=[app.state.factory.beta._engine]) as statements:
        release.set()
        await _drain_managed_launches()
    assert [sql for sql in statements if "beta_factory" in sql] == []


@pytest.mark.asyncio
async def test_a_link_paused_and_resumed_before_its_first_fire_still_starts(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resume activates a marked watcher with no session yet; its next fire sends the prompt."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    binding = linked.json()
    tasks = app.state.scheduled_task_store
    path = f"{_links(project)}/{binding['id']}"

    async def shown() -> str:
        links = (await client.get(_links(project))).json()["data"]
        return next(link for link in links if link["id"] == binding["id"])["manager_state"]

    assert (await client.post(f"{path}/pause")).status_code == 200
    assert tasks.get(binding["manager_task_id"]).state == "paused"
    assert await shown() == "paused"
    # Repair of the paused link starts a replacement that stays paused, and says so.
    repaired = await client.post(f"{path}/repair")
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["manager_state"] == "paused" and await shown() == "paused"
    binding = repaired.json()
    resumed = await client.post(f"{path}/resume")
    assert resumed.status_code == 200, resumed.text
    assert await shown() == "starting"
    watcher = tasks.get(binding["manager_task_id"])
    assert watcher.state == "active" and watcher.session_id is None
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    startup = FakeStartupInputs()
    await _fire_on_sandbox(app, watcher, fake=fake, startup=startup)
    session_id = tasks.get(watcher.id).session_id
    assert session_id is not None
    assert [item["session_id"] for item in startup.enqueued] == [session_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["reply", "tool_call"])
async def test_a_marker_left_after_the_bind_never_discards_a_used_session(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    evidence: str,
) -> None:
    """A watcher that ran keeps its session and transcript once its host is detached."""
    from omnigent.entities import FunctionCallData, MessageData, NewConversationItem
    from omnigent.server.routes import sessions
    from tests.server.test_factory_beta_slack_link import _fire

    fake = _fake_launcher()
    app, project, task, binding_id = await _sandbox_first_start_watcher(make)
    beta = app.state.factory.beta
    update = beta.update_claim_metadata

    def marker_clear_fails(*args: Any, **kwargs: Any) -> Any:
        if args[3].get("manager_initializing", "kept") is None:
            raise RuntimeError("the database is unavailable")
        return update(*args, **kwargs)

    monkeypatch.setattr(beta, "update_claim_metadata", marker_clear_fails)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    conversations = app.state.factory.conversation_store
    tasks = app.state.scheduled_task_store
    session_id = tasks.get(task.id).session_id
    assert _binding_payload(app, project, binding_id)["manager_initializing"] == task.id
    update(
        project,
        slack_link.BINDING_KIND,
        binding_id,
        {"slack_recovery": {"v": 1, "complete": False, "channel_id": "C0FIRSTSTART"}},
        claim_kind=slack_link.CLAIM_KIND,
    )
    reply = MessageData(
        role="assistant",
        agent="manager",
        content=[{"type": "output_text", "text": "CHECKED_THROUGH: 2026-12-12T10:00:00Z"}],
    )
    # The first turn got as far as a reply, or only as far as a tool call, then failed.
    call = FunctionCallData(
        agent="manager", name="sys_session_message", arguments="{}", call_id="c"
    )
    item = (
        NewConversationItem(type="message", response_id="turn", data=reply)
        if evidence == "reply"
        else NewConversationItem(type="function_call", response_id="turn", data=call)
    )
    conversations.append(session_id, [item])
    for run in tasks.list_runs(task.id)[0]:
        if run.status in ("starting", "running"):
            tasks.update_run(run.id, status="failed", finished_at=int(time.time()))
    bound = conversations.get_conversation(session_id)
    conversations.clear_host_binding(session_id, expected_host_id=bound.host_id)
    await _fire(app, tasks.get(task.id))
    assert tasks.get(task.id).session_id == session_id
    assert conversations.get_conversation(session_id) is not None
    # Its transcript is kept, including the first turn's reply or tool call.
    assert item.type in [kept.type for kept in conversations.list_items(session_id).data]
    # A continuing run never carries the Repair record, even while the marker remains.
    conversations.set_host_id(session_id, bound.host_id, workspace="/home/u")
    prompts: list[str] = []
    await _fire(app, tasks.get(task.id), prompts=prompts)
    assert prompts and "<omnigent-slack-recovery>" not in prompts[0]


@pytest.mark.asyncio
async def test_an_unconfirmed_input_notice_still_keeps_the_session(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A notice other than a failed launch's means the input was submitted, so it may have run."""
    from omnigent.entities import ErrorData, NewConversationItem
    from omnigent.server.routes import sessions
    from tests.server.test_factory_beta_slack_link import _fire

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    beta = app.state.factory.beta
    update = beta.update_claim_metadata

    def marker_clear_fails(*args: Any, **kwargs: Any) -> Any:
        if args[3].get("manager_initializing", "kept") is None:
            raise RuntimeError("the database is unavailable")
        return update(*args, **kwargs)

    monkeypatch.setattr(beta, "update_claim_metadata", marker_clear_fails)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    conversations = app.state.factory.conversation_store
    tasks = app.state.scheduled_task_store
    session_id = tasks.get(task.id).session_id
    # The input was submitted, but its echo never came back.
    notice = ErrorData(source="execution", code="startup_input_failed", message="Unconfirmed")
    conversations.append(
        session_id,
        [NewConversationItem(type="error", response_id="startup_unconfirmed_1", data=notice)],
    )
    for run in tasks.list_runs(task.id)[0]:
        if run.status in ("starting", "running"):
            tasks.update_run(run.id, status="failed", finished_at=int(time.time()))
    bound = conversations.get_conversation(session_id)
    conversations.clear_host_binding(session_id, expected_host_id=bound.host_id)
    await _fire(app, tasks.get(task.id))
    assert tasks.get(task.id).session_id == session_id
    assert conversations.get_conversation(session_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_id", "retried"),
    [
        ("startup_launch_failed", True),
        ("startup_launch_runner_0123456789abcdef", True),
        ("startup_launch_withdrawn", False),
    ],
)
async def test_only_a_failed_launchs_own_notices_leave_a_session_never_started(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    response_id: str,
    retried: bool,
) -> None:
    """A failed launch's notice starts fresh; a withdrawn move's notice may follow a turn."""
    from omnigent.entities import ErrorData, NewConversationItem
    from omnigent.server.routes import sessions
    from tests.server.test_factory_beta_slack_link import _fire

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake, failures=1))
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    tasks = app.state.scheduled_task_store
    failed_session = tasks.get(task.id).session_id
    notice = ErrorData(source="execution", code="startup_input_failed", message="Not delivered")
    app.state.factory.conversation_store.append(
        failed_session, [NewConversationItem(type="error", response_id=response_id, data=notice)]
    )
    await _fire(app, tasks.get(task.id))
    assert (tasks.get(task.id).session_id != failed_session) is retried


@pytest.mark.asyncio
async def test_deleting_a_project_stops_its_sandbox_managers_sandbox(
    make: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retention stops the watcher's own sandbox before retiring it; the Lead's is untouched."""
    from omnigent.errors import OmnigentError
    from omnigent.factory.beta.slack_manager import stop_deleted_project_managers
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests.server.test_factory_beta import ALICE

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    sandbox = _sandbox_id_under(app, watcher)
    assert sandbox is not None
    tasks = app.state.scheduled_task_store
    for run in tasks.list_runs(watcher.id)[0]:
        if run.status in ("starting", "running"):
            tasks.update_run(run.id, status="succeeded", finished_at=int(time.time()))
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=ALICE)
    # Retention runs the bounded cleanup on a worker thread, again until it completes.
    for _ in range(5):
        try:
            await asyncio.to_thread(stop_deleted_project_managers, app.state.factory, project)
            break
        except OmnigentError as pending:
            assert "pending" in pending.message
    else:
        raise AssertionError("the deleted project's cleanup never completed")
    assert sandbox in fake.terminated and "sb-lead" not in fake.terminated
    assert app.state.scheduled_task_store.get(watcher.id) is None
    session = app.state.factory.conversation_store.get_conversation(watcher.session_id)
    assert session is None or session.host_id is None
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == watcher.id


@pytest.mark.asyncio
async def test_a_failed_attempts_late_cleanup_leaves_the_retrys_sandbox_running(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fails before creating a sandbox, B registers under the same host, then A cleans up."""
    from omnigent.server.routes import sessions
    from omnigent.server.scheduled import fire as fire_module

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    tasks = app.state.scheduled_task_store

    async def fails_before_creating(**_kwargs: Any) -> None:
        raise RuntimeError("the sandbox profile could not be loaded")

    monkeypatch.setattr(sessions, "_run_managed_launch", fails_before_creating)
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    attempt_a = tasks.get(task.id)
    reached, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(
        sessions, "_run_managed_launch", _Launches(app, fake, before_bind=(reached, release))
    )
    startup = FakeStartupInputs()
    await _poll_sandbox(app, attempt_a, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    attempt_b = tasks.get(task.id)
    assert attempt_b.session_id != attempt_a.session_id
    # The retry is older than a full page of skipped polls when A finishes cleanup.
    for offset in range(21):
        tasks.create_run(uuid.uuid4().hex, task.id, "skipped", int(time.time()) + offset + 1)
    deps = _deps_for_app(app, fake=fake, startup=startup)
    await fire_module._end_failed_first_start(
        deps, attempt_a, attempt_a.session_id, "late cleanup", "launch_failed"
    )
    release.set()
    await _drain_managed_launches()
    sandbox_b = _sandbox_id_under(app, attempt_b)
    assert sandbox_b is not None and sandbox_b not in fake.terminated
    bound = app.state.factory.conversation_store.get_conversation(attempt_b.session_id)
    assert bound.host_id is not None
    runs = [run for run in tasks.list_runs(task.id)[0] if run.conversation_id == bound.id]
    assert runs and all(run.status != "failed" for run in runs)
    assert [item["session_id"] for item in startup.enqueued] == [attempt_b.session_id]


@pytest.mark.asyncio
async def test_a_failed_sandbox_stop_keeps_the_deleted_projects_watcher_for_the_next_pass(
    make: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watcher is retired only once its sandbox is stopped, so a later pass retries."""
    from omnigent.errors import OmnigentError
    from omnigent.factory.beta.slack_manager import stop_deleted_project_managers
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests.server.test_factory_beta import ALICE

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    _binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    sandbox = _sandbox_id_under(app, watcher)
    tasks = app.state.scheduled_task_store
    for run in tasks.list_runs(watcher.id)[0]:
        if run.status in ("starting", "running"):
            tasks.update_run(run.id, status="succeeded", finished_at=int(time.time()))
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=ALICE)
    teardown = app.state.factory.slack_manager_teardown

    def fails_once(task: Any) -> None:
        monkeypatch.setattr(app.state.factory, "slack_manager_teardown", teardown)
        raise RuntimeError("the database is unavailable")

    monkeypatch.setattr(app.state.factory, "slack_manager_teardown", fails_once)
    for _ in range(5):
        try:
            await asyncio.to_thread(stop_deleted_project_managers, app.state.factory, project)
            break
        except OmnigentError as pending:
            assert "pending" in pending.message
    else:
        raise AssertionError("the deleted project's cleanup never completed")
    assert sandbox in fake.terminated
    assert tasks.get(watcher.id) is None
