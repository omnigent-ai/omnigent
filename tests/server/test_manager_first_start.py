"""A Slack manager watcher's first start on a managed sandbox, through the real fire path.

Every row uses real stores; only the sandbox provider and the managed launch are fakes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.factory.beta import slack_link
from omnigent.server.managed_hosts import ManagedLaunchTracker
from omnigent.server.scheduled.fire import FireDeps, build_on_fire
from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS
from omnigent.server.scheduled.schedule import continued_sandbox_host_id
from tests._helpers.statements import recorded_statements
from tests.server.scheduled.test_fire import FakeStartupInputs, _drain, _drain_managed_launches
from tests.server.test_factory_beta_slack_link import (  # noqa: F401 - the make fixture
    _features,
    _fire,
    _link,
    _links,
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


class _Launches:
    """Stands in for the managed launch: registers a sandbox under the fire's derived host.

    The first *failures* attempts fail after their sandbox registers. *park* is a
    ``(point, reached, release)`` triple that holds each attempt at ``before_register``,
    ``before_bind`` or ``after_bind``.
    """

    def __init__(
        self,
        app: Any,
        fake: Any,
        *,
        failures: int = 0,
        park: tuple[str, asyncio.Event, asyncio.Event] | None = None,
    ) -> None:
        self.app, self.fake, self.failures, self.park = app, fake, failures, park
        self.provisioned: list[str] = []

    async def _reach(self, point: str) -> None:
        if self.park is not None and self.park[0] == point:
            _point, reached, release = self.park
            reached.set()
            await asyncio.wait_for(release.wait(), 30)

    async def __call__(self, **kwargs: Any) -> None:
        sandbox_id = f"sb-{uuid.uuid4().hex[:8]}"
        self.provisioned.append(sandbox_id)
        kwargs["tracker"].get(kwargs["session_id"]).started_sandbox_id = sandbox_id
        await self._reach("before_register")
        host = self.app.state.host_store.register_managed_host(
            host_id=kwargs["host_id"],
            name=f"stub-{sandbox_id}",
            user_id=kwargs["owner"],
            token="t",
            token_expires_at=int(time.time()) + 3600,
            provider=self.fake.provider,
            sandbox_id=sandbox_id,
        )
        await self._reach("before_bind")
        if len(self.provisioned) <= self.failures:
            raise RuntimeError("the sandbox image failed to start")
        self.app.state.factory.conversation_store.set_host_id(
            kwargs["session_id"], host.host_id, workspace="/home/u"
        )
        await self._reach("after_bind")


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


async def _linked_watcher(client: Any, app: Any, project: str) -> tuple[dict[str, Any], Any]:
    """A sandbox Lead's Link: an active watcher with no session yet, shown as starting."""
    linked = await _link(client, project)
    assert linked.status_code == 200, linked.text
    assert linked.json()["manager_state"] == "starting"
    binding = linked.json()
    return binding, app.state.scheduled_task_store.get(binding["manager_task_id"])


async def _started_watcher(
    app: Any, client: Any, project: str, fake: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], Any]:
    """A sandbox Lead's linked watcher, after its own first start has bound a sandbox."""
    from omnigent.server.routes import sessions

    binding, watcher = await _linked_watcher(client, app, project)
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, watcher, fake=fake, startup=FakeStartupInputs())
    return binding, app.state.scheduled_task_store.get(watcher.id)


async def _repair(client: Any, project: str, binding: dict[str, Any]) -> Any:
    return await client.post(f"{_links(project)}/{binding['id']}/repair")


async def _first_start(make: Any) -> tuple[Any, Any, str, dict[str, Any], Any, Any]:  # noqa: F811
    """A sandbox Lead's linked watcher, before its first start."""
    fake = _fake_launcher()
    app, client, project = await _sandbox_lead(make, fake)
    binding, watcher = await _linked_watcher(client, app, project)
    return app, client, project, binding, watcher, fake


def _deadline(task: Any) -> int:
    """When a marked first start stalls: 20 minutes after its first fire, on the next hour."""
    return (task.created_at // 3600 + 1) * 3600 + 20 * 60


async def _shown(client: Any, project: str, binding_id: str) -> dict[str, Any]:
    """The link as the settings page lists it."""
    links = (await client.get(_links(project))).json()["data"]
    return next(link for link in links if link["id"] == binding_id)


# Guards Factory-off parity on every sandbox path; a reviewer would miss it because each path
# reads the binding at a different point, and one gate placed after a read still passes review.
@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["poll", "repair", "bind_after_off"])
async def test_factory_off_a_sandbox_manager_makes_no_beta_reads_and_starts_nothing(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    from omnigent.server.routes import sessions
    from tests._helpers.statements import recorded_statements

    app, client, project, binding, watcher, fake = await _first_start(make)
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, park=("before_bind", reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    sent = "1700000000.000100"
    if step == "bind_after_off":
        # A Repair's replacement: its first start carries the saved record.
        record = {"v": 1, "complete": True, "channel_id": "C0FACTORY", "sent": [sent]}
        app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {"slack_recovery": record},
            claim_kind=slack_link.CLAIM_KIND,
        )
        await _poll_sandbox(app, watcher, fake=fake, startup=FakeStartupInputs())
        await asyncio.wait_for(reached.wait(), 30)
    flags = app.state.feature_flags
    _features(app, "-factory")
    with recorded_statements(engines=[app.state.factory.beta._engine]) as statements:
        if step == "poll":
            run = await _fire_on_sandbox(app, watcher, fake=fake, startup=FakeStartupInputs())
            assert (run.status, run.error_code) == ("skipped", "factory_disabled")
        elif step == "repair":
            assert (await _repair(client, project, binding)).status_code == 404
        else:
            release.set()
            await _drain_managed_launches()
    assert [sql for sql in statements if "beta_factory" in sql] == []
    assert len(launches.provisioned) == (1 if step == "bind_after_off" else 0)
    assert app.state.scheduled_task_store.get(watcher.id).state == "active"
    if step == "bind_after_off":
        await _withhold_then_replace(app, watcher, fake, monkeypatch, flags, sent)


async def _withhold_then_replace(
    app: Any, watcher: Any, fake: Any, monkeypatch: Any, flags: Any, sent: str
) -> None:
    """Factory off fails the bound start's first prompt; back on, the next poll starts again."""
    from starlette.datastructures import Headers

    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes import sessions
    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.startup_inputs import ManagedStartupInputs

    tasks = app.state.scheduled_task_store
    bound = tasks.get(watcher.id)
    inputs = ManagedStartupInputs(app.state.factory.conversation_store, HostRegistry())

    async def never_sent(*_args: Any) -> dict[str, Any]:
        raise AssertionError("a prompt was sent while Factory was off")

    inputs.dispatch = never_sent
    prompt = {"role": "user", "content": [{"type": "input_text", "text": "Poll"}]}
    saved = await inputs.enqueue(
        bound.session_id,
        SessionEventInput(type="message", data={"type": "message", **prompt}),
        user_id=bound.user_id,
        headers=Headers({}),
    )
    try:
        await inputs._deliver(app, bound.session_id, saved)
    finally:
        await inputs.shutdown()
    app.state.feature_flags = flags
    startup = FakeStartupInputs()
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    await _fire_on_sandbox(app, tasks.get(watcher.id), fake=fake, startup=startup)
    replaced = tasks.get(watcher.id).session_id
    assert replaced not in (None, bound.session_id)
    [first] = [item["event"] for item in startup.enqueued if item["session_id"] == replaced]
    text = json.dumps(first.data)
    assert "<omnigent-slack-recovery>" in text and sent in text


# Guards the three-attempt cap however the third attempt ends, with the real startup-input
# writer; a reviewer would miss it because only the launch path runs the give-up, and the
# writer's failure notice looks like a session that started.
@pytest.mark.asyncio
@pytest.mark.parametrize("third", ["server", "registration_timeout", "recovery"])
async def test_three_failed_first_starts_end_in_needs_repair_with_no_live_sandbox(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    third: str,
) -> None:
    from omnigent.server.routes import sessions
    from omnigent.server.startup_inputs import session_inputs

    caplog.set_level(logging.INFO, logger="omnigent.factory.slack_manager_fire")
    app, client, project, binding, task, fake = await _first_start(make)
    tasks = app.state.scheduled_task_store
    startup = session_inputs(app)
    assert startup is not None
    launches = _Launches(app, fake, failures=3)
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    for _ in range(2 if third != "server" else 3):
        await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    never = asyncio.Event()
    if third == "registration_timeout":
        launches.park = ("before_bind", asyncio.Event(), never)
        await _fire_claimed(app, task, fake=fake, startup=startup, registration_timeout_s=0.2)
    elif third == "recovery":
        now = int(time.time())
        session_id = tasks.get(task.id).session_id
        tasks.create_run(
            uuid.uuid4().hex,
            task.id,
            "failed",
            now,
            conversation_id=session_id,
            finished_at=now,
            error="the third start did not finish",
            error_code="startup_expired",
        )
    # A further poll makes no fourth attempt.
    await _poll_sandbox(app, task, fake=fake, startup=startup)
    never.set()
    await _drain_managed_launches()
    assert len(launches.provisioned) == (2 if third == "recovery" else 3)
    assert set(launches.provisioned) <= set(fake.terminated)
    assert tasks.get(task.id).state == "paused"
    assert "manager_session_missing" not in [run.error_code for run in tasks.list_runs(task.id)[0]]
    if third == "server":
        last = app.state.factory.conversation_store.list_items(tasks.get(task.id).session_id)
        assert [(item.type, item.response_id) for item in last.data] == [
            ("error", "startup_launch_failed")
        ]
    link = await _shown(client, project, binding["id"])
    assert link["manager_state"] == "needs_repair"
    assert link["manager_reason"].startswith("The Slack manager's sandbox didn't start: ")
    assert link["manager_reason"].endswith("Use Repair to try again.")
    # The give-up names its Factory and watcher once, by ids and enums only.
    failures = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "factory_watcher_start_failed"
    ]
    assert failures == [
        {
            "project_id": project,
            "connection_kind": "slack_binding",
            "connection_id": binding["id"],
            "provider": "slack",
            "task_id": task.id,
        }
    ]


# A first start can stall before or after its session exists; Repair must reset its clock.
@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["sessionless", "unbound", "failed"])
async def test_a_stalled_first_start_needs_repair_and_gets_a_fresh_deadline(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    start: str,
    record_property: Any,
) -> None:
    from omnigent.server.routes import sessions
    from omnigent.server.startup_inputs import ManagedStartupInputs, session_inputs

    app, client, project, binding, task, fake = await _first_start(make)
    startup = session_inputs(app) if start == "failed" else FakeStartupInputs()
    assert startup is not None
    if start != "sessionless":
        monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake, failures=1))
        await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    if start != "failed":
        now = _deadline(task) - 1
        monkeypatch.setattr(time, "time", lambda: now)
        await _shown(client, project, binding["id"])
        with recorded_statements(engines=[sa.Engine]) as starting_statements:
            shown = await _shown(client, project, binding["id"])
        assert shown["manager_state"] == "starting"
        now += 2
        # A poll's task write must not extend the current watcher's deadline.
        app.state.scheduled_task_store.update(task.id, last_run_at=now)
        with recorded_statements(engines=[sa.Engine]) as expired_statements:
            shown = await _shown(client, project, binding["id"])
        counts = [
            len([sql for sql in statements if not sql.startswith("PRAGMA")])
            for statements in (starting_statements, expired_statements)
        ]
        record_property("connections_get_statements", json.dumps(counts))
        assert counts[0] == counts[1]
        assert shown["manager_state"] == "needs_repair"
        assert shown["manager_reason"] == "The watcher didn't finish starting."
    else:
        # A failed launch retries, so its link shows starting until the deadline.
        assert (await _shown(client, project, binding["id"]))["manager_state"] == "starting"
        now = _deadline(task) + 1
        monkeypatch.setattr(time, "time", lambda: now)
        shown = await _shown(client, project, binding["id"])
        assert shown["manager_reason"] == "The watcher didn't finish starting."
    repaired = await _repair(client, project, binding)
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["manager_state"] == "starting"
    replacement = app.state.scheduled_task_store.get(repaired.json()["manager_task_id"])
    assert replacement.id != task.id
    assert replacement.created_at == now
    now = _deadline(replacement) - 1
    assert (await _shown(client, project, binding["id"]))["manager_state"] == "starting"
    now += 2
    assert (await _shown(client, project, binding["id"]))["manager_state"] == "needs_repair"
    if isinstance(startup, ManagedStartupInputs):
        await startup.shutdown()


# Guards when the poll after a failed first start starts fresh: a start recovery left open
# holds it until the stale cutoff, and only a failed launch's own notices mean it never ran; a
# reviewer would miss it because seven fixes went into these two checks.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("left", "retried"),
    [
        ("open_start", False),
        ("stale_open_start", True),
        ("startup_unconfirmed_1", False),
        ("startup_launch_withdrawn", False),
        ("startup_launch_runner_0123456789abcdef", True),
        ("unmarked", False),
        ("archived", False),
        ("shared", False),
    ],
)
async def test_the_poll_after_a_failed_first_start_starts_fresh_only_when_it_never_ran(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    left: str,
    retried: bool,
    record_property: Any,
) -> None:
    from omnigent.entities import ErrorData, NewConversationItem
    from omnigent.server.routes import sessions
    from omnigent.server.scheduled import fire as fire_module
    from omnigent.server.startup_inputs import ManagedStartupInputs, session_inputs

    app, client, project, binding, task, fake = await _first_start(make)
    startup = session_inputs(app) if left == "unmarked" else FakeStartupInputs()
    assert startup is not None
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake, failures=1))
    monkeypatch.setattr(fire_module, "_LAUNCH_START_WAIT_S", 0.5)
    await _fire_on_sandbox(app, task, fake=fake, startup=startup)
    tasks = app.state.scheduled_task_store
    failed_session = tasks.get(task.id).session_id
    if left == "unmarked":
        from omnigent.factory.beta.watcher_health import INITIALIZING_FIELD

        assert (await _shown(client, project, binding["id"]))["manager_state"] == "starting"
        assert app.state.factory.beta.update_claim_metadata(
            project,
            slack_link.BINDING_KIND,
            binding["id"],
            {INITIALIZING_FIELD: None},
            claim_kind=slack_link.CLAIM_KIND,
        )
    elif left == "archived":
        app.state.factory.conversation_store.update_conversation(failed_session, archived=True)
    elif left == "shared":
        from omnigent.server.auth import LEVEL_READ
        from tests.server.test_factory_beta import BOB

        app.state.permission_store.grant(BOB, failed_session, LEVEL_READ)
    elif left.endswith("open_start"):
        stale = left == "stale_open_start"
        began = int(time.time()) - (STALE_RUN_MAX_AGE_SECONDS + 60 if stale else 0)
        tasks.create_run(
            uuid.uuid4().hex, task.id, "starting", began, conversation_id=failed_session
        )
    else:
        notice = ErrorData(source="execution", code="startup_input_failed", message="Not sent")
        item = NewConversationItem(type="error", response_id=left, data=notice)
        app.state.factory.conversation_store.append(failed_session, [item])
    retry = _Launches(app, fake)
    monkeypatch.setattr(sessions, "_run_managed_launch", retry)
    permissions = app.state.permission_store
    grants = permissions.list_direct_for_session(failed_session)
    reads: list[str] = []
    list_failed_runs = tasks.list_failed_runs
    monkeypatch.setattr(
        tasks,
        "list_failed_runs",
        lambda task_id, **kwargs: reads.append(task_id) or list_failed_runs(task_id, **kwargs),
    )
    await _poll_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    await _drain_managed_launches()
    assert (tasks.get(task.id).session_id != failed_session) is retried
    assert len(retry.provisioned) == (1 if retried else 0)
    # One fire reads the attempts once, whichever check caps them.
    assert len(reads) <= 1
    if left in ("archived", "shared"):
        # The owner's change is kept: the failed session is never discarded.
        assert app.state.factory.conversation_store.get_conversation(failed_session) is not None
        assert permissions.list_direct_for_session(failed_session) == grants
    if left == "unmarked":
        from omnigent.stores.conversation_store import STARTUP_SETTLED_BY_LABEL

        with recorded_statements(engines=[sa.Engine], own_work_only=True) as failed_statements:
            shown = await _shown(client, project, binding["id"])
        assert shown["manager_state"] == "needs_repair"
        assert "Repair" in shown["manager_reason"]
        [refused] = [run for run in tasks.list_runs(task.id)[0] if run.status == "skipped"]
        assert (refused.error, tasks.get(task.id).state) == (shown["manager_reason"], "paused")
        conversations = app.state.factory.conversation_store
        # Even an empty settlement marker distinguishes a move from an initial launch.
        tasks.update(task.id, state="active")  # The refused poll paused the watcher.
        conversations.set_labels(failed_session, {STARTUP_SETTLED_BY_LABEL: ""})
        assert (await _shown(client, project, binding["id"]))["manager_state"] == "active"
        conversations.delete_label(failed_session, STARTUP_SETTLED_BY_LABEL)
        repaired = await _repair(client, project, binding)
        assert repaired.status_code == 200, repaired.text
        replacement = tasks.get(repaired.json()["manager_task_id"])
        assert replacement.id != task.id
        assert repaired.json()["manager_state"] == "starting"
        await _fire_on_sandbox(app, replacement, fake=fake, startup=startup)
        replacement = tasks.get(replacement.id)
        assert replacement.session_id not in (None, failed_session)
        assert conversations.get_conversation(replacement.session_id).host_id is not None
        await _shown(client, project, binding["id"])
        with recorded_statements(engines=[sa.Engine], own_work_only=True) as healthy_statements:
            shown = await _shown(client, project, binding["id"])
        assert shown["manager_state"] == "active"
        failed_queries = [sql for sql in failed_statements if not sql.startswith("PRAGMA")]
        healthy_queries = [sql for sql in healthy_statements if not sql.startswith("PRAGMA")]
        record_property(
            "connections_get_statements",
            json.dumps({"failed": len(failed_queries), "healthy": len(healthy_queries)}),
        )
        assert len(failed_queries) <= len(healthy_queries)
        if isinstance(startup, ManagedStartupInputs):
            await startup.shutdown()


# Guards the fence on a failed attempt's late cleanup; a reviewer would miss it because the
# retry registers under the same derived host id, so the cleanup's host read finds the retry's.
@pytest.mark.asyncio
async def test_a_failed_attempts_late_cleanup_leaves_the_retrys_sandbox_running(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions
    from omnigent.server.scheduled import fire as fire_module

    app, _client, _project, _binding, task, fake = await _first_start(make)
    tasks = app.state.scheduled_task_store

    async def fails_before_creating(**_kwargs: Any) -> None:
        raise RuntimeError("the sandbox profile could not be loaded")

    monkeypatch.setattr(sessions, "_run_managed_launch", fails_before_creating)
    await _fire_on_sandbox(app, task, fake=fake, startup=FakeStartupInputs())
    attempt_a = tasks.get(task.id)
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, park=("before_bind", reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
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
    assert _sandbox_id_under(app, attempt_b) not in (None, *fake.terminated)
    runs = [
        run for run in tasks.list_runs(task.id)[0] if run.conversation_id == attempt_b.session_id
    ]
    assert runs and all(run.status != "failed" for run in runs)
    assert [item["session_id"] for item in startup.enqueued] == [attempt_b.session_id]


# Guards Unlink racing a claimed first start, then Factory off; a reviewer would miss the late
# bind because Unlink returns before the launch registers its sandbox.
@pytest.mark.asyncio
async def test_unlink_before_a_first_start_registers_leaves_no_sandbox_or_prompt(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions

    app, client, project, binding, watcher, fake = await _first_start(make)
    tasks = app.state.scheduled_task_store
    reached, release = asyncio.Event(), asyncio.Event()
    launches = _Launches(app, fake, park=("before_register", reached, release))
    monkeypatch.setattr(sessions, "_run_managed_launch", launches)
    startup = FakeStartupInputs()
    firing = asyncio.create_task(
        _fire_claimed(app, watcher, fake=fake, startup=startup, registration_timeout_s=30)
    )
    await asyncio.wait_for(reached.wait(), 30)
    removed = await asyncio.wait_for(client.delete(f"{_links(project)}/{binding['id']}"), 30)
    assert removed.status_code == 200, removed.text
    _features(app, "-factory")
    release.set()
    await asyncio.wait_for(firing, 60)
    await _drain_managed_launches()
    current = tasks.get(watcher.id)
    assert current is None or current.state == "deleted"
    assert launches.provisioned and set(launches.provisioned) <= set(fake.terminated)
    assert "sb-lead" not in fake.terminated
    assert "running" not in [run.status for run in tasks.list_runs(watcher.id)[0]]
    saved = {item["session_id"] for item in startup.enqueued}
    assert saved <= {session_id for session_id, _reason in startup.launch_failures}


# Guards that a first prompt saved before Unlink or Factory off is never sent once its runner
# connects; a reviewer would miss it because delivery starts on connect, before the fire's check.
@pytest.mark.asyncio
@pytest.mark.parametrize("stopped_by", ["unlink", "bind_after_off"])
async def test_a_first_prompt_saved_before_unlink_is_never_delivered(
    make: Any,  # noqa: F811
    stopped_by: str,
) -> None:
    from starlette.datastructures import Headers

    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.scheduled import fire as fire_module
    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.startup_inputs import ManagedStartupInputs

    app, client, project, binding, watcher, _fake = await _first_start(make)
    conversations = app.state.factory.conversation_store
    session = conversations.create_conversation(
        agent_id=watcher.agent_id,
        runner_id="runner_first_start",
        # The first fire's own labels: its watcher, and the manager-target mark.
        labels=fire_module._session_labels(watcher),
    )
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    sent: list[str] = []

    async def dispatch(_context: Any, session_id: str, _event: Any) -> dict[str, Any]:
        sent.append(session_id)
        return {"queued": True}

    inputs.dispatch = dispatch
    prompt = {"role": "user", "content": [{"type": "input_text", "text": "Poll"}]}
    saved = await inputs.enqueue(
        session.id,
        SessionEventInput(type="message", data={"type": "message", **prompt}),
        user_id=watcher.user_id,
        headers=Headers({}),
    )
    if stopped_by == "unlink":
        removed = await client.delete(f"{_links(project)}/{binding['id']}")
        assert removed.status_code == 200, removed.text
    else:
        _features(app, "-factory")
    # The runner connects afterwards and delivery runs, as on the host's replica.
    try:
        await inputs._deliver(app, session.id, saved)
        assert sent == []
        assert conversations.get_item(session.id, saved.id).status == "failed"
    finally:
        await inputs.shutdown()


# Guards Pause → Repair → Resume when the first hourly fire is 55 minutes away; a reviewer
# would miss it because each takes its own sessionless branch and other rows fire at once.
@pytest.mark.asyncio
async def test_a_link_paused_repaired_and_resumed_before_its_first_fire_still_starts(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions
    from omnigent.server.scheduled.scheduler import ScheduledTaskScheduler

    real_time, hour = time.time, (int(time.time()) // 3600 + 1) * 3600
    shift = [hour - 55 * 60 - real_time()]  # The link is made at :05.
    monkeypatch.setattr(time, "time", lambda: real_time() + shift[0])
    app, client, project, binding, _watcher, fake = await _first_start(make)
    path = f"{_links(project)}/{binding['id']}"
    assert (await client.post(f"{path}/pause")).status_code == 200
    repaired = await client.post(f"{path}/repair")
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["manager_state"] == "paused"
    assert (await _shown(client, project, binding["id"]))["manager_state"] == "paused"
    assert (await client.post(f"{path}/resume")).status_code == 200
    assert (await _shown(client, project, binding["id"]))["manager_state"] == "starting"
    watcher = app.state.scheduled_task_store.get(repaired.json()["manager_task_id"])
    monkeypatch.setattr(sessions, "_run_managed_launch", _Launches(app, fake))
    startup = FakeStartupInputs()
    armed: list[tuple[float, Any]] = []
    scheduler = ScheduledTaskScheduler(
        app.state.scheduled_task_store,
        build_on_fire(_deps_for_app(app, fake=fake, startup=startup)),
        now=lambda: time.time(),
        schedule_call=lambda delay, fire: armed.append((delay, fire)),
        cancel_call=lambda _timer: None,
    )
    scheduler.add(watcher)
    assert round(time.time() + armed[0][0]) == hour
    shift[0] = hour - real_time()
    await armed[0][1]()
    await _drain()
    await _drain_managed_launches()
    session_id = app.state.scheduled_task_store.get(watcher.id).session_id
    assert session_id is not None
    assert [item["session_id"] for item in startup.enqueued] == [session_id]


# Guards a deleted project's sandbox stop, retried when its first stop fails; a reviewer
# would miss it because retiring the watcher first would lose the only pointer to its sandbox.
@pytest.mark.asyncio
async def test_deleting_a_project_stops_its_sandbox_managers_sandbox_and_retries(
    make: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    passes: list[OmnigentError] = []

    def fails_once(task: Any) -> None:
        monkeypatch.setattr(app.state.factory, "slack_manager_teardown", teardown)
        raise RuntimeError("the database is unavailable")

    monkeypatch.setattr(app.state.factory, "slack_manager_teardown", fails_once)
    for _ in range(5):
        try:
            await asyncio.to_thread(stop_deleted_project_managers, app.state.factory, project)
            break
        except OmnigentError as pending:
            passes.append(pending)
    assert passes and all("pending" in error.message for error in passes)
    assert sandbox in fake.terminated and "sb-lead" not in fake.terminated
    assert tasks.get(watcher.id) is None


# Guards the privacy rule that a manager's session stays owner-only with default-public on;
# a reviewer misses it because the grant is made deep in the managed launch.
@pytest.mark.asyncio
async def test_owner_only_with_default_public_on_then_the_next_fire_uses_the_session(
    make: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default-public on: one owner grant and no public grant; the next fire continues it."""
    from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_PUBLIC
    from omnigent.server.routes import sessions

    app, _client, _project, _binding, task, fake = await _first_start(make)
    app.state.default_public_sessions = lambda: "all"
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
