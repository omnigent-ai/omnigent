"""A Slack manager watcher's first start on a managed sandbox, through the real fire path."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.factory.beta import slack_link, slack_manager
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


# ── Repair for a sandbox Lead: a marked replacement attaches, then swaps in ────────────


class _Launches:
    """Stands in for the managed launch: registers a sandbox under the fire's derived host.

    *failures* attempts fail after their sandbox registers. *before_bind* parks an attempt
    before its host binds, as a (reached, release) pair of events.
    """

    def __init__(
        self,
        app: Any,
        fake: Any,
        *,
        failures: int = 0,
        before_bind: tuple[asyncio.Event, asyncio.Event] | None = None,
        after_bind: tuple[asyncio.Event, asyncio.Event] | None = None,
    ) -> None:
        self.app, self.fake = app, fake
        self.failures, self.before_bind, self.after_bind = failures, before_bind, after_bind
        self.provisioned: list[str] = []

    async def __call__(self, **kwargs: Any) -> None:
        sandbox_id = f"sb-{uuid.uuid4().hex[:8]}"
        self.provisioned.append(sandbox_id)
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
    """A project whose Lead runs in a managed sandbox, with the lazy-start flag on."""
    from tests.server.test_managed_hosts import _injected_config

    app, client, project, _session = await make("factory", opted_in=True, people=True)
    _mount_automations(app)
    lead = app.state.factory.live_router_session(app.state.factory.project(project))
    app.state.host_store.bind_sandbox(lead.host_id, provider="fake", sandbox_id="sb-lead")
    app.state.factory.slack_manager_tasks().configure_dispatch(True)
    app.state.sandbox_config = _injected_config(fake)
    _features(app, LAZY_FEATURES)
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


def _candidate_of(app: Any, project: str, binding_id: str) -> Any:
    candidate_id = _binding_payload(app, project, binding_id).get("manager_candidate_task_id")
    return app.state.scheduled_task_store.get(candidate_id) if candidate_id else None


@pytest.mark.asyncio
async def test_flag_off_repair_for_a_sandbox_lead_is_refused_and_adds_no_replacement(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flag off: a sandbox Lead's Repair is refused with a conflict and leaves no replacement."""
    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    _features(app, "factory")
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 409, repaired.text
    stored = _binding_payload(app, project, binding["id"])
    assert stored.get("manager_candidate_task_id") is None
    assert stored["manager_task_id"] == watcher.id


@pytest.mark.asyncio
async def test_two_repairs_of_a_sandbox_lead_leave_one_marked_replacement(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replacement is created active and marked, with no session, and only one is kept."""
    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    first, second = await asyncio.gather(
        _repair(client, project, binding), _repair(client, project, binding)
    )
    assert sorted([first.status_code, second.status_code]) in ([200, 200], [200, 409])
    stored = _binding_payload(app, project, binding["id"])
    kept = stored["manager_candidate_task_id"]
    for response in (first, second):
        if response.status_code == 200:
            other = response.json().get("manager_candidate_task_id")
            assert other == kept or app.state.scheduled_task_store.get(other) is None
    candidate = app.state.scheduled_task_store.get(kept)
    assert candidate.state == "active" and candidate.session_id is None
    assert candidate.execution_target == "managed_sandbox"
    assert stored["manager_initializing"] == kept
    assert stored["manager_task_id"] == watcher.id


@pytest.mark.asyncio
async def test_a_replacement_attaches_without_a_prompt_and_swaps_in_once_usable(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Until the swap the old watcher keeps the link; then only the replacement does."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    watcher_sandbox = _sandbox_id_under(app, watcher)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    reached, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(
        sessions, "_run_managed_launch", _Launches(app, fake, before_bind=(reached, release))
    )
    startup = FakeStartupInputs()
    firing = asyncio.create_task(_fire_on_sandbox(app, candidate, fake=fake, startup=startup))
    await asyncio.wait_for(reached.wait(), 30)
    mid = _binding_payload(app, project, binding["id"])
    assert mid["manager_task_id"] == watcher.id
    assert app.state.scheduled_task_store.get(watcher.id).session_id == watcher.session_id
    release.set()
    attach = await firing
    assert startup.enqueued == []
    assert attach.status == "succeeded", attach.error
    # The attach alone does not swap: the old watcher keeps the link until the next poll.
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == watcher.id
    assert stored["manager_candidate_task_id"] == candidate.id
    await _fire_on_sandbox(app, candidate, fake=fake, startup=startup)
    assert startup.enqueued == []
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == candidate.id
    assert stored.get("manager_candidate_task_id") is None
    assert stored.get("manager_initializing") is None
    assert app.state.scheduled_task_store.get(watcher.id) is None
    assert fake.terminated == [watcher_sandbox]
    # The attach succeeded; the swap poll's run was skipped, with no prompt sent.
    statuses = sorted(
        run.status for run in app.state.scheduled_task_store.list_runs(candidate.id)[0]
    )
    assert statuses == ["skipped", "succeeded"]


@pytest.mark.asyncio
async def test_unlink_during_a_replacement_start_leaves_no_host_session_or_watcher(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlink is not held by the start: it removes the replacement's host, session and task."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    reached, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(
        sessions, "_run_managed_launch", _Launches(app, fake, before_bind=(reached, release))
    )
    firing = asyncio.create_task(
        _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    )
    await asyncio.wait_for(reached.wait(), 30)
    session_id = app.state.scheduled_task_store.get(candidate.id).session_id
    candidate_sandbox = _sandbox_id_under(app, candidate)
    watcher_sandbox = _sandbox_id_under(app, watcher)
    removed = await asyncio.wait_for(client.delete(f"{_links(project)}/{binding['id']}"), 30)
    assert removed.status_code == 200, removed.text
    release.set()
    await firing
    assert app.state.factory.beta.get_doc(project, slack_link.BINDING_KIND, binding["id"]) is None
    assert app.state.scheduled_task_store.get(candidate.id) is None
    assert app.state.scheduled_task_store.get(watcher.id) is None
    assert app.state.factory.conversation_store.get_conversation(session_id) is None
    assert {candidate_sandbox, watcher_sandbox} <= set(fake.terminated)


@pytest.mark.asyncio
async def test_pause_during_a_replacement_start_removes_it_and_keeps_the_old_watcher_paused(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Pause accepted mid-start stops the swap; the replacement's sandbox is torn down."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    reached, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(
        sessions, "_run_managed_launch", _Launches(app, fake, before_bind=(reached, release))
    )
    firing = asyncio.create_task(
        _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    )
    await asyncio.wait_for(reached.wait(), 30)
    paused = await asyncio.wait_for(client.post(f"{_links(project)}/{binding['id']}/pause"), 30)
    assert paused.status_code == 200, paused.text
    candidate_sandbox = _sandbox_id_under(app, candidate)
    release.set()
    assert (await firing).status == "succeeded"
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == watcher.id
    assert stored.get("manager_candidate_task_id") is None
    assert app.state.scheduled_task_store.get(candidate.id) is None
    assert app.state.scheduled_task_store.get(watcher.id).state == "paused"
    assert candidate_sandbox in fake.terminated


@pytest.mark.asyncio
async def test_at_most_one_sandbox_is_left_after_a_replacement_retry(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed attempt's sandbox is torn down before the retry; the retry's is the one left."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    watcher_sandbox = _sandbox_id_under(app, watcher)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    launches = _Launches(app, fake, failures=1)
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    statuses = sorted(
        run.status for run in app.state.scheduled_task_store.list_runs(candidate.id)[0]
    )
    assert statuses == ["failed", "succeeded"]
    assert len(launches.provisioned) == 2
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    alive = {watcher_sandbox, *launches.provisioned} - set(fake.terminated)
    assert alive == {launches.provisioned[1]}


@pytest.mark.asyncio
async def test_a_replacement_that_fails_three_times_leaves_no_sandbox(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The third failure removes the replacement and its sandboxes; the old watcher is kept."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    launches = _Launches(app, fake, failures=3)
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    for _ in range(3):
        await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    assert len(launches.provisioned) == 3
    assert set(launches.provisioned) <= set(fake.terminated)
    stored = _binding_payload(app, project, binding["id"])
    assert stored.get("manager_candidate_task_id") is None
    assert app.state.scheduled_task_store.get(candidate.id) is None
    assert stored["manager_task_id"] == watcher.id
    assert app.state.scheduled_task_store.get(watcher.id).state == "active"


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
async def test_polls_during_a_first_start_make_no_second_attempt(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polls at +2 and +4 minutes while a start waits to bind: one launch, one attempt."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    _features(app, LAZY_FEATURES)
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, before_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    tasks = app.state.scheduled_task_store
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    session_id = tasks.get(task.id).session_id
    for _ in range(2):
        await _poll_sandbox(app, task, fake=fake, startup=startup)
    assert len(launches.provisioned) == 1
    assert tasks.get(task.id).session_id == session_id
    statuses = [run.status for run in tasks.list_runs(task.id)[0]]
    assert statuses.count("skipped") == 2
    assert "failed" not in statuses
    release.set()
    await _drain_managed_launches()
    assert len(launches.provisioned) == 1
    assert tasks.get(task.id).session_id == session_id
    # Only the one attempt that bound delivers its prompt.
    assert [item["session_id"] for item in startup.enqueued] == [session_id]


@pytest.mark.asyncio
async def test_a_poll_during_the_attach_holds_and_the_next_poll_after_it_swaps(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll once the replacement's host is bound sends no prompt; the swap alone decides."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, after_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    await _poll_sandbox(app, candidate, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    await _poll_sandbox(app, candidate, fake=fake, startup=startup)
    assert startup.enqueued == []
    assert len(launches.provisioned) == 1
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == watcher.id
    release.set()
    await _drain_managed_launches()
    assert startup.enqueued == []
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == watcher.id
    await _poll_sandbox(app, candidate, fake=fake, startup=startup)
    assert startup.enqueued == []
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == candidate.id


@pytest.mark.asyncio
async def test_flag_off_mid_start_removes_the_replacement_and_keeps_the_watcher(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning the flag off after the bind refuses the swap and removes the replacement."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    watcher_sandbox = _sandbox_id_under(app, watcher)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, after_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    await _poll_sandbox(app, candidate, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    _features(app, "factory")
    release.set()
    await _drain_managed_launches()
    await _fire_on_sandbox(app, candidate, fake=fake, startup=startup)
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == watcher.id
    assert stored.get("manager_candidate_task_id") is None
    assert app.state.scheduled_task_store.get(candidate.id) is None
    assert launches.provisioned[0] in fake.terminated
    assert watcher_sandbox not in fake.terminated
    assert startup.enqueued == []


@pytest.mark.asyncio
async def test_a_pause_between_the_check_and_the_swap_discards_the_replacement(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Pause that lands after the replacement was checked still stops the swap."""
    from omnigent.factory.beta import slack_manager
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    launches = _Launches(app, fake)
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())

    real_swap = slack_manager._swap_in_candidate

    def pause_then_swap(*args: Any, **kwargs: Any) -> Any:
        # Pause lands after the replacement was validated, before the swap reads the binding.
        app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"desired_state": "paused"},
            claim_kind=slack_link.CLAIM_KIND,
        )
        return real_swap(*args, **kwargs)

    monkeypatch.setattr(slack_manager, "_swap_in_candidate", pause_then_swap)
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == watcher.id
    assert stored.get("manager_candidate_task_id") is None
    assert app.state.scheduled_task_store.get(candidate.id) is None
    assert launches.provisioned[0] in fake.terminated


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
    _features(app, LAZY_FEATURES)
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
async def test_many_polls_during_a_start_still_make_one_attempt(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twelve polls, more than a page of runs, while one start holds: still one launch."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    _features(app, LAZY_FEATURES)
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, before_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    for _ in range(12):
        await _poll_sandbox(app, task, fake=fake, startup=startup)
    assert len(launches.provisioned) == 1
    statuses = [run.status for run in app.state.scheduled_task_store.list_runs(task.id)[0]]
    assert statuses.count("skipped") == 12 and "failed" not in statuses
    release.set()
    await _drain_managed_launches()
    assert len(launches.provisioned) == 1


@pytest.mark.asyncio
async def test_a_failed_teardown_keeps_the_replaced_watcher_until_a_later_unlink(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swap commits even if the old sandbox fails to stop; the old watcher stays pending."""
    from omnigent.factory.beta import slack_manager
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    watcher_sandbox = _sandbox_id_under(app, watcher)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    real_teardown = slack_manager.teardown_automation_sandbox

    def refuse_once(factory: Any, task: Any) -> None:
        if task.id == watcher.id:
            raise slack_manager.OmnigentError(
                "teardown failed", code=slack_manager.ErrorCode.CONFLICT
            )
        real_teardown(factory, task)

    monkeypatch.setattr(slack_manager, "teardown_automation_sandbox", refuse_once)
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == candidate.id
    assert stored.get("manager_pending_retirement") == {"v": 1, "task_id": watcher.id}
    assert app.state.scheduled_task_store.get(watcher.id) is not None
    assert watcher_sandbox not in fake.terminated
    monkeypatch.setattr(slack_manager, "teardown_automation_sandbox", real_teardown)
    removed = await client.delete(f"{_links(project)}/{binding['id']}")
    assert removed.status_code == 200, removed.text
    assert watcher_sandbox in fake.terminated
    assert app.state.scheduled_task_store.get(watcher.id) is None


@pytest.mark.asyncio
async def test_a_bound_replacement_left_unswapped_is_swapped_in_by_the_next_poll(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement a restart left bound and unswapped is swapped in by the next poll."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, after_bind=(reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    await _poll_sandbox(app, candidate, fake=fake, startup=startup)
    await asyncio.wait_for(reached.wait(), 30)
    tasks = app.state.scheduled_task_store
    for run in tasks.list_runs(candidate.id)[0]:
        if run.status == "running":
            tasks.update_run(run.id, status="failed", finished_at=int(time.time()), error="lost")
    release.set()
    await _drain_managed_launches()
    assert _binding_payload(app, project, binding["id"])["manager_task_id"] == watcher.id
    await _poll_sandbox(app, candidate, fake=fake, startup=startup)
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == candidate.id
    assert stored.get("manager_candidate_task_id") is None
    assert startup.enqueued == []


@pytest.mark.asyncio
async def test_an_unusable_replacement_session_is_removed_at_the_swap(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement whose session no longer qualifies never replaces the working watcher."""
    from omnigent.factory.beta import slack_manager
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    launches = _Launches(app, fake)
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    real_usable = slack_manager._usable_manager_session

    def unusable_for_candidate(factory: Any, task: Any) -> Any:
        return None if task.id == candidate.id else real_usable(factory, task)

    monkeypatch.setattr(slack_manager, "_usable_manager_session", unusable_for_candidate)
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_task_id"] == watcher.id
    assert app.state.scheduled_task_store.get(candidate.id) is None
    assert launches.provisioned[0] in fake.terminated


@pytest.mark.asyncio
async def test_a_start_unsettled_past_its_lease_still_holds_the_next_poll(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A starting run whose lease lapsed, with its launch unsettled, keeps the watcher held."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, _project, task, _binding_id = await _sandbox_first_start_watcher(make)
    _features(app, LAZY_FEATURES)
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
    _features(app, LAZY_FEATURES)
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
    _features(app, LAZY_FEATURES)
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
    """With the flag off and a connected host, Unlink never tears anything down."""
    app, client, project, binding, _original = await _manager(make)
    calls: list[Any] = []
    monkeypatch.setattr(app.state.factory, "slack_manager_teardown", calls.append)
    removed = await client.delete(f"{_links(project)}/{binding['id']}")
    assert removed.status_code == 200, removed.text
    assert calls == []


def _binding_of_unknown_version(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reads of the link's binding report version 2; the stored row is unchanged."""
    import dataclasses

    beta = app.state.factory.beta

    def reading(read: Any) -> Any:
        def wrapped(project_id: str, kind: str, key: str, *args: Any, **kwargs: Any) -> Any:
            doc = read(project_id, kind, key, *args, **kwargs)
            if doc is None or kind != slack_link.BINDING_KIND:
                return doc
            return dataclasses.replace(doc, payload={**doc.payload, "v": 2})

        return wrapped

    monkeypatch.setattr(beta, "get_doc", reading(beta.get_doc))
    monkeypatch.setattr(beta, "get_doc_after_gate", reading(beta.get_doc_after_gate))


@pytest.mark.asyncio
async def test_an_unknown_binding_version_leaves_the_replacement_untouched(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A binding whose version is unknown refuses the poll, swap and retirement alike."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    launches = _Launches(app, fake)
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    _binding_of_unknown_version(app, monkeypatch)
    before = _binding_payload(app, project, binding["id"])
    run = await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    assert (run.status, launches.provisioned) == ("skipped", [])
    factory = app.state.factory
    assert slack_manager.adopt_candidate(factory, project, binding["id"], candidate.id) is False
    assert (
        slack_manager.retire_candidate(factory, project, binding["id"], candidate.id) == "failed"
    )
    assert _binding_payload(app, project, binding["id"]) == before
    assert app.state.scheduled_task_store.get(candidate.id) is not None
    assert app.state.scheduled_task_store.get(watcher.id).state == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["returns_false", "raises"])
async def test_a_failed_session_discard_keeps_the_replacement_task_and_pointer(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """A failed discard, returned False or raised, stops before the task is deleted."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, _watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    assert app.state.scheduled_task_store.get(candidate.id).session_id is not None

    def discard(session_id: str) -> bool | None:
        if failure == "raises":
            raise RuntimeError("the session store is unavailable")
        return False

    monkeypatch.setattr(app.state.factory, "slack_manager_discard_session", discard)
    removed = await client.delete(f"{_links(project)}/{binding['id']}")
    assert removed.status_code == 409, removed.text
    assert app.state.scheduled_task_store.get(candidate.id) is not None
    assert (
        _binding_payload(app, project, binding["id"])["manager_candidate_task_id"] == candidate.id
    )


@pytest.mark.asyncio
async def test_a_swap_that_fails_for_a_reason_other_than_a_conflict_keeps_the_replacement(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a lost compare-and-swap removes the replacement; other failures keep it."""
    from omnigent.server.routes import sessions

    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _started_watcher(app, client, project, fake, monkeypatch)
    assert (await _repair(client, project, binding)).status_code == 200
    candidate = _candidate_of(app, project, binding["id"])
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())

    def broken_swap(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the binding store is unavailable")

    monkeypatch.setattr(slack_manager, "_swap_in_candidate", broken_swap)
    await _fire_on_sandbox(app, candidate, fake=fake, startup=FakeStartupInputs())
    assert app.state.scheduled_task_store.get(candidate.id) is not None
    stored = _binding_payload(app, project, binding["id"])
    assert stored["manager_candidate_task_id"] == candidate.id
    assert stored["manager_task_id"] == watcher.id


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
    _features(app, LAZY_FEATURES)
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
    binding = {"id": binding_id, "manager_task_id": task.id, "channel_id": "C0FIRSTSTART"}
    assert manager_state(app.state.factory, app.state.factory.project(project), binding) == (
        "needs_repair"
    )
