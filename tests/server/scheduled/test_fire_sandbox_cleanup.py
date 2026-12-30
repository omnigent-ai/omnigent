"""Scheduled sandbox cleanup through real stores and a controlled provider."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlHost, SqlScheduledTaskRun
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import ScheduledTaskRun
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import (
    ManagedLaunchTracker,
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
)
from omnigent.server.routes import sessions
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.dispatch_scheduler import StartupLease
from omnigent.server.scheduled.fire import ClaimedRunExecutor, FireDeps
from omnigent.server.scheduled.schedule import continued_sandbox_host_id
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.statements import recorded_statements
from tests.server.helpers import FakeSandboxLauncher
from tests.server.scheduled.test_fire import (
    FakeAgentStore,
    FakePermissionStore,
    FakeStartupInputs,
    _FakeAgent,
)
from tests.server.scheduled.test_scheduler import FakeClock

_AGENT_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "sandbox-cleanup-agent").hex
_LEASE_SECONDS = 120
_FLAG_ON = {"OMNIGENT_FEATURES": "scheduled_run_sandbox_cleanup"}
# Newer than every seeded earlier run, so it is the task's newest run.
_CURRENT_SCHEDULED_AT = 2_000_000_000


class _ControlledLauncher(FakeSandboxLauncher):
    """A provider with a sandbox quota, whose teardown can be held or fail for chosen ids."""

    def __init__(self, *, held: bool = False, capacity: int | None = None) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        if not held:
            self.release.set()
        self.capacity = capacity
        self.fail_ids: set[str] = set()
        self.provision_failures = 0

    def provision(self, name: str) -> str:
        active = len(self.provisioned_names) - len(self.terminated)
        if self.capacity is not None and active >= self.capacity:
            self.provision_failures += 1
            raise RuntimeError("sandbox quota exhausted")
        return super().provision(name)

    def terminate(self, sandbox_id: str) -> None:
        self.entered.set()
        self.release.wait(10)
        if sandbox_id in self.fail_ids:
            raise RuntimeError("provider refused the teardown")
        super().terminate(sandbox_id)


@pytest.fixture(autouse=True)
def _frozen_budget_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow runner can't spend the cleanup budget; the budget tests set their own readings."""
    monkeypatch.setattr(fire_mod, "_budget_clock", lambda: 0.0)


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    scheduled = SqlAlchemyScheduledTaskStore(db_uri)
    scheduled.configure_dispatch(True)
    return scheduled


def _make_env(
    db_uri: str,
    store: SqlAlchemyScheduledTaskStore,
    launcher: _ControlledLauncher,
    *,
    conversation_db_uri: str | None = None,
):
    config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://test.example.com",
            launcher_factory=lambda: launcher,
            token_ttl_s=3600,
            provider="modal",
        )
    )
    return SimpleNamespace(
        db_uri=db_uri,
        conversation_db_uri=conversation_db_uri or db_uri,
        store=store,
        hosts=HostStore(db_uri),
        conversations=SqlAlchemyConversationStore(
            db_uri, conversation_storage_location=conversation_db_uri
        ),
        launcher=launcher,
        config=config,
    )


@pytest.fixture
def env(db_uri: str, store: SqlAlchemyScheduledTaskStore):
    return _make_env(db_uri, store, _ControlledLauncher())


def _deps(env: Any, *, enabled: bool = True) -> FireDeps:
    flags = resolve_feature_flags(_FLAG_ON if enabled else {})
    return FireDeps(
        scheduled_task_store=env.store,
        agent_store=FakeAgentStore({_AGENT_ID: _FakeAgent(_AGENT_ID)}),
        conversation_store=env.conversations,
        permission_store=FakePermissionStore(),
        host_store=env.hosts,
        host_registry=None,
        sandbox_config=env.config,
        managed_launches=ManagedLaunchTracker(),
        startup_inputs=FakeStartupInputs(),
        app_state=SimpleNamespace(feature_flags=flags),
    )


def _task(store: SqlAlchemyScheduledTaskStore, *, session_mode: str = "new") -> Any:
    kwargs: dict[str, Any] = {"execution_target": "managed_sandbox", "host_id": None}
    kwargs["workspace"] = None
    if session_mode == "continue":
        kwargs["session_mode"] = "continue"
    created = store.create(
        uuid.uuid4().hex,
        "nightly",
        "do the thing",
        "FREQ=HOURLY",
        None,
        _AGENT_ID,
        "UTC",
        **kwargs,
    )
    return store.get(created.id)


def _managed_host(env: Any, host_id: str | None = None, *, sandbox_id: str | None = None):
    """A managed host with a sandbox, registered offline with a fresh heartbeat."""
    host_id = host_id or uuid.uuid4().hex
    return env.hosts.register_managed_host(
        host_id=host_id,
        name=f"box-{host_id[:12]}",
        user_id="local",
        token="test-token",
        provider="modal",
        sandbox_id=sandbox_id or f"sb-{host_id[:12]}",
        token_expires_at=int(time.time()) + 3600,
    )


def _set_host(env: Any, host: Any, *, status: str, seconds_ago: int) -> None:
    """Set a host row's status and heartbeat, as the tunnels and reaper observe them."""
    with get_or_create_engine(env.db_uri).begin() as connection:
        connection.execute(
            update(SqlHost)
            .where(SqlHost.host_id == host.host_id)
            .values(status=encode_host_status(status), updated_at=int(time.time()) - seconds_ago)
        )


def _offline_host(env: Any, *, seconds_ago: int = 3600):
    """A managed host offline for longer than the grace window."""
    host = _managed_host(env)
    _set_host(env, host, status="offline", seconds_ago=seconds_ago)
    return env.hosts.get_host(host.host_id)


def _session(env: Any, host_id: str | None) -> str:
    return env.conversations.create_conversation(host_id=host_id, workspace="/workspace").id


def _run(
    store: SqlAlchemyScheduledTaskStore,
    task: Any,
    conversation_id: str | None,
    *,
    scheduled_at: int,
    status: str = "succeeded",
) -> ScheduledTaskRun:
    """A legacy-shaped run row: it records a session but no host."""
    return store.create_run(
        uuid.uuid4().hex,
        task.id,
        status,
        scheduled_at,
        conversation_id=conversation_id,
        fired_at=scheduled_at,
        finished_at=scheduled_at if status == "succeeded" else None,
    )


def _current_run(env: Any, task: Any) -> ScheduledTaskRun:
    return _run(env.store, task, None, scheduled_at=_CURRENT_SCHEDULED_AT, status="running")


def _queue_pending_input(env: Any, conversation_id: str) -> None:
    """A message queued while the session could not take it: a pending startup input."""
    env.conversations.append(
        conversation_id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                stable_id=uuid.uuid4().hex,
                data=MessageData(role="user", content=[{"type": "input_text", "text": "next"}]),
            )
        ],
    )


def _satellite(env: Any, parent: str, kind: str) -> str:
    """A side chat or sub-agent child of *parent*; both run on the parent's runner."""
    if kind == "side_chat":
        return env.conversations.create_conversation(side_chat_parent_id=parent).id
    return env.conversations.create_conversation(parent_conversation_id=parent, title="child").id


def _kept(env: Any, host: Any) -> bool:
    return env.hosts.get_host(host.host_id) is not None


def _assert_retired(env: Any, host: Any, conversation: str | None) -> None:
    """The provider terminated the sandbox, the host row is gone, and the session is unbound."""
    assert env.launcher.terminated == [host.sandbox_id]
    assert env.hosts.get_host(host.host_id, include_deleted=True) is None
    if conversation is not None:
        assert env.conversations.get_conversation(conversation, label_keys=()).host_id is None
    if conversation is not None:
        assert env.conversations.get_conversation(conversation, label_keys=()).host_id is None


def _assert_kept(env: Any, host: Any) -> None:
    assert _kept(env, host)
    assert env.launcher.terminated == []


# ── Eligibility, through the real stores ─────────────────────────────────────


async def _arrange(env, store, task, case: str):
    """Seed one earlier run for *case*; returns (host, session, expected_retired)."""
    if case == "user_host":
        host = env.hosts.upsert_on_connect(uuid.uuid4().hex, "laptop", "local")
    elif case == "continue_mode_host":
        host = _managed_host(
            env, continued_sandbox_host_id(task.id, task.workspace_id), sandbox_id="sb-cont"
        )
        _set_host(env, host, status="offline", seconds_ago=3600)
    elif case in ("online_host", "stale_online_host"):
        host = _offline_host(env)
        _set_host(env, host, status="online", seconds_ago=0 if case == "online_host" else 3600)
    elif case == "connected_runner_heartbeat":
        host = _offline_host(env)
        env.hosts.heartbeat(host.host_id)  # a tunnel or runner refreshed the heartbeat
    elif case == "connected_runner_stamp":
        host = _offline_host(env)
    else:
        host = _offline_host(env)
    host = env.hosts.get_host(host.host_id)
    if case == "connected_runner_stamp":
        # The runner has its own tunnel, which stamps its session's runner liveness, while the
        # host's heartbeat has gone stale.
        conversation = env.conversations.create_conversation(
            host_id=host.host_id, runner_id="runner-live", workspace="/workspace"
        ).id
        env.conversations.touch_runner_liveness(["runner-live"], int(time.time()))
    else:
        conversation = _session(env, host.host_id)
    if case == "unfinished_run":
        _run(store, task, conversation, scheduled_at=1000, status="running")
    else:
        _run(store, task, conversation, scheduled_at=1000)
    if case == "parent_pending_elicitation":
        env.conversations.set_pending_elicitation_count(conversation, 1)
    elif case == "parent_pending_input":
        _queue_pending_input(env, conversation)
    elif case in ("side_chat_pending_elicitation", "child_pending_elicitation"):
        kind = "side_chat" if case.startswith("side_chat") else "child"
        satellite = _satellite(env, conversation, kind)
        env.conversations.set_pending_elicitation_count(satellite, 1)
    elif case == "child_pending_input":
        _queue_pending_input(env, _satellite(env, conversation, "child"))
    elif case == "side_chat_pending_input":
        _queue_pending_input(env, _satellite(env, conversation, "side_chat"))
    elif case == "nested_child":
        child = _satellite(env, conversation, "child")
        _satellite(env, child, "child")
    elif case == "idle_child":
        _satellite(env, conversation, "child")
    elif case == "idle_side_chat":
        _satellite(env, conversation, "side_chat")
    elif case == "bound_to_another_session":
        _session(env, host.host_id)
    return host, conversation


@pytest.mark.parametrize(
    ("case", "retired"),
    [
        ("offline_stale_run", True),
        ("stale_online_host", True),
        ("idle_child", True),
        ("idle_side_chat", True),
        ("online_host", False),
        ("connected_runner_heartbeat", False),
        ("connected_runner_stamp", False),
        ("parent_pending_elicitation", False),
        ("parent_pending_input", False),
        ("side_chat_pending_elicitation", False),
        ("child_pending_elicitation", False),
        ("child_pending_input", False),
        ("side_chat_pending_input", False),
        ("nested_child", False),
        ("user_host", False),
        ("continue_mode_host", False),
        ("bound_to_another_session", False),
    ],
)
async def test_retirement_eligibility(env, store, case: str, retired: bool) -> None:
    task = _task(store)
    host, conversation = await _arrange(env, store, task, case)
    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)
    if retired:
        _assert_retired(env, host, conversation)
    else:
        _assert_kept(env, host)


async def test_a_run_whose_stored_status_is_running_on_an_offline_host_is_retired(
    env, store
) -> None:
    """A stored running status on an offline host is stale: no runner can be connected."""
    task = _task(store)
    host = _offline_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)
    env.conversations.set_session_live_status(conversation, "running")

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    _assert_retired(env, host, conversation)


async def test_an_unfinished_run_is_not_a_candidate(env, store) -> None:
    task = _task(store)
    host = _offline_host(env)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000, status="running")

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    _assert_kept(env, host)


# ── Admission races: the host and the session are re-read under their locks ──


async def test_a_host_that_came_online_after_the_read_is_refused(env, store) -> None:
    host = _offline_host(env)
    conversation = _session(env, host.host_id)
    snapshot = env.hosts.get_host(host.host_id)  # what the candidate read saw

    env.hosts.heartbeat(host.host_id)  # the host connects before the lock is taken
    tombstone = env.conversations.retire_idle_run_sandbox(
        host.host_id,
        expected_host=snapshot,
        conversation_id=conversation,
        offline_before=int(time.time()) - fire_mod.SANDBOX_CLEANUP_OFFLINE_S,
    )

    assert tombstone is None
    _assert_kept(env, host)


async def _claimed_finished_run(store, task, *, host_id: str, conversation_id: str) -> None:
    """A run whose claim recorded *host_id*, finished as succeeded."""
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=host_id,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    lease = StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)
    await lease.attach_session(conversation_id)
    await lease.finish("running", conversation_id=conversation_id)
    store.update_run(run.id, status="succeeded", finished_at=int(clock.now()))


async def test_a_recorded_host_is_retired_not_the_sessions_replacement(env, store) -> None:
    """The run's sandbox is the host its claim recorded, even after the session moved on."""
    task = _task(store)
    recorded = _offline_host(env)
    replacement = _offline_host(env)
    conversation = _session(env, replacement.host_id)  # now bound to the replacement
    await _claimed_finished_run(
        store, task, host_id=recorded.host_id, conversation_id=conversation
    )

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert env.launcher.terminated == [recorded.sandbox_id]
    assert _kept(env, replacement)
    assert (
        env.conversations.get_conversation(conversation, label_keys=()).host_id
        == replacement.host_id
    )


# ── Window, cap, and ordering ────────────────────────────────────────────────


async def test_earlier_runs_are_torn_down_newest_first_and_capped_at_ten(env, store) -> None:
    task = _task(store)
    hosts = []
    for index in range(12):
        host = _offline_host(env)
        hosts.append(host)
        _run(store, task, _session(env, host.host_id), scheduled_at=1000 + index)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    newest_ten = list(reversed(hosts))[:10]
    assert env.launcher.terminated == [host.sandbox_id for host in newest_ten]
    assert all(env.hosts.get_host(host.host_id) is None for host in newest_ten)
    assert all(_kept(env, host) for host in hosts[:2])


async def test_the_scan_window_holds_one_hundred_earlier_runs_and_never_the_current_run(
    env, store
) -> None:
    task = _task(store)
    target = _offline_host(env)
    _run(store, task, _session(env, target.host_id), scheduled_at=500)
    for index in range(99):  # 99 earlier runs with no sandbox, newer than the target
        _run(store, task, None, scheduled_at=1000 + index)
    # The current run is finished on an offline host; it must never be retired.
    current_host = _offline_host(env)
    current = _run(
        store, task, _session(env, current_host.host_id), scheduled_at=_CURRENT_SCHEDULED_AT
    )

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, current.id)

    # The target is the 100th earlier run, so it is still inside the window.
    assert env.launcher.terminated == [target.sandbox_id]
    assert _kept(env, current_host)


async def test_the_earlier_runs_hosts_are_read_in_one_batch(env, store, monkeypatch) -> None:
    task = _task(store)
    for index in range(20):  # live hosts
        host = _managed_host(env)
        run = _run(store, task, _session(env, host.host_id), scheduled_at=1000 + index)
        with get_or_create_engine(env.db_uri).begin() as connection:
            connection.execute(
                update(SqlScheduledTaskRun)
                .where(SqlScheduledTaskRun.id == run.id)
                .values(host_id=host.host_id)
            )
    current = _current_run(env, task)
    single_reads: list[str] = []
    batch_reads: list[set[str]] = []
    retire = AsyncMock(return_value=False)
    monkeypatch.setattr(fire_mod, "_retire_idle_run_sandbox", retire)
    real_get_host, real_get_hosts = env.hosts.get_host, env.hosts.get_hosts
    monkeypatch.setattr(
        env.hosts,
        "get_host",
        lambda host_id, **kwargs: single_reads.append(host_id) or real_get_host(host_id, **kwargs),
    )
    monkeypatch.setattr(
        env.hosts,
        "get_hosts",
        lambda host_ids: batch_reads.append(set(host_ids)) or real_get_hosts(host_ids),
    )

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, current.id)

    assert single_reads == []
    assert len(batch_reads) == 1 and len(batch_reads[0]) == 20
    # A live host is left alone without locking its row.
    retire.assert_not_awaited()


async def test_a_failed_batch_read_skips_teardown_without_failing_the_fire(
    env, store, monkeypatch
) -> None:
    task = _task(store)
    host = _offline_host(env)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000)
    current = _current_run(env, task)

    def unavailable(host_ids: set[str]) -> dict:
        raise RuntimeError("host table unavailable")

    monkeypatch.setattr(env.hosts, "get_hosts", unavailable)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, current.id)

    # The sandbox stays for a later fire to free; the fire itself is not failed.
    assert env.launcher.terminated == []
    _assert_kept(env, host)


@pytest.mark.parametrize(
    ("session_mode", "execution_target"),
    [("continue", "managed_sandbox"), ("new", "connected_host")],
)
async def test_callers_that_must_not_clean_up_keep_their_sandboxes(
    env, store, session_mode: str, execution_target: str
) -> None:
    host = _offline_host(env)
    connected = execution_target == "connected_host"
    task = store.create(
        uuid.uuid4().hex,
        "other-kind",
        "do the thing",
        "FREQ=HOURLY",
        None,
        _AGENT_ID,
        "UTC",
        execution_target=execution_target,
        session_mode=session_mode,
        host_id=host.host_id if connected else None,
        workspace="/repo" if connected else None,
    )
    task = store.get(task.id)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    _assert_kept(env, host)


async def test_a_failed_teardown_does_not_stop_the_rest_or_fail_the_fire(db_uri, store) -> None:
    launcher = _ControlledLauncher()
    env = _make_env(db_uri, store, launcher)
    task = _task(store)
    healthy = _offline_host(env)
    failing = _offline_host(env)
    _run(store, task, _session(env, healthy.host_id), scheduled_at=1000)
    _run(store, task, _session(env, failing.host_id), scheduled_at=1001)
    launcher.fail_ids.add(failing.sandbox_id)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    # Provider errors are best-effort in teardown: the newest run is torn down first, the
    # failing one stays a tombstone for retry, and the older healthy run is still torn down.
    assert launcher.terminated == [healthy.sandbox_id]
    assert env.hosts.get_host(failing.host_id) is None
    tombstone = env.hosts.get_host(failing.host_id, include_deleted=True)
    assert tombstone is not None and tombstone.sandbox_id == failing.sandbox_id


# ── Budget, rechecked before each commit ─────────────────────────────────────


async def test_the_budget_clock_crossing_the_deadline_stops_the_next_retirement(
    env, store, monkeypatch, caplog
) -> None:
    """The first retirement starts inside the budget; the clock crosses it before the second."""
    caplog.set_level(logging.WARNING)
    readings = iter([0.0, 0.0, 0.0, 10.0])
    monkeypatch.setattr(fire_mod, "_budget_clock", lambda: next(readings, 10.0))
    task = _task(store)
    newer = _offline_host(env)
    older = _offline_host(env)
    _run(store, task, _session(env, newer.host_id), scheduled_at=1001)
    _run(store, task, _session(env, older.host_id), scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    assert env.launcher.terminated == [newer.sandbox_id]
    assert _kept(env, older)
    assert "cleanup budget" in caplog.text


async def test_the_budget_recheck_refuses_a_retirement_that_is_no_longer_in_budget(
    env, store, monkeypatch
) -> None:
    """The deadline passes between the candidate check and the commit: nothing is written."""
    readings = iter([0.0, 0.0])  # the deadline is set and the candidate check passes
    monkeypatch.setattr(fire_mod, "_budget_clock", lambda: next(readings, 10.0))
    task = _task(store)
    host = _offline_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    _assert_kept(env, host)
    assert env.conversations.get_conversation(conversation, label_keys=()).host_id == host.host_id


# ── Cancellation and durable state ───────────────────────────────────────────


async def test_cancelling_during_a_teardown_leaves_a_durable_tombstone(db_uri, store) -> None:
    launcher = _ControlledLauncher(held=True)
    env = _make_env(db_uri, store, launcher)
    task = _task(store)
    host = _offline_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)

    cleanup = asyncio.create_task(
        fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)
    )
    assert await asyncio.to_thread(launcher.entered.wait, 10)
    cleanup.cancel()
    launcher.release.set()
    with pytest.raises(asyncio.CancelledError):
        await cleanup

    # The tombstone and the unbinding were committed before the provider call started.
    tombstone = env.hosts.get_host(host.host_id, include_deleted=True)
    assert tombstone is not None and tombstone.sandbox_id == host.sandbox_id
    assert env.hosts.get_host(host.host_id) is None
    assert env.conversations.get_conversation(conversation, label_keys=()).host_id is None


# ── Feature flag ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_flag_gates_every_cleanup_read_and_teardown(env, store, enabled: bool) -> None:
    task = _task(store)
    host = _offline_host(env)
    _run(store, task, _session(env, host.host_id), scheduled_at=1000)
    current = _current_run(env, task)  # written before recording, so only cleanup is counted

    with recorded_statements(env.db_uri) as statements:
        await fire_mod._free_earlier_run_sandboxes(_deps(env, enabled=enabled), task, current.id)

    if enabled:
        assert statements
        assert env.launcher.terminated == [host.sandbox_id]
    else:
        assert statements == []
        assert env.launcher.terminated == []
        _assert_kept(env, host)


# ── Fire path: provisioning succeeds only after cleanup frees quota ──────────


async def _fire_managed_task(
    env, store, monkeypatch, deps: FireDeps, earlier_host_id: str
) -> list[str]:
    """Run one managed claimed fire through the real launch path; returns the provisioned ids.

    Only the managed launch function is substituted. Its provider call goes to the
    quota-enforcing launcher, so provisioning succeeds only if cleanup freed quota.
    """
    launcher = env.launcher
    provisioned: list[str] = []

    async def launch(**kwargs: Any) -> None:
        provisioned.append(launcher.provision(f"fire-{kwargs['session_id'][:8]}"))

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    monkeypatch.setattr(sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(sessions, "_dispatch_session_event_to_runner", AsyncMock())
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    task = _task(store)
    _run(store, task, _session(env, earlier_host_id), scheduled_at=1000)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    lease = StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)
    try:
        await ClaimedRunExecutor(deps).fire(task, lease)
    finally:
        await asyncio.gather(*list(sessions._managed_launch_tasks), return_exceptions=True)
    return provisioned


def _quota_env(db_uri, store):
    """An env whose quota is full: one earlier offline run holds the only sandbox."""
    launcher = _ControlledLauncher(capacity=1)
    env = _make_env(db_uri, store, launcher)
    earlier_sandbox = launcher.provision("earlier")
    earlier = _managed_host(env, sandbox_id=earlier_sandbox)
    _set_host(env, earlier, status="offline", seconds_ago=3600)
    return env, earlier


@pytest.mark.parametrize(("enabled", "launches"), [(True, 1), (False, 0)])
async def test_a_fire_provisions_only_after_cleanup_frees_quota(
    db_uri, store, monkeypatch, enabled: bool, launches: int
) -> None:
    """With the hook removed the quota is still full, so the new sandbox cannot be provisioned."""
    env, earlier = _quota_env(db_uri, store)
    provisioned = await _fire_managed_task(
        env, store, monkeypatch, _deps(env, enabled=enabled), earlier.host_id
    )

    assert len(provisioned) == launches
    assert (env.launcher.provision_failures == 0) is enabled
    assert env.launcher.terminated == ([earlier.sandbox_id] if enabled else [])


class _RaisingFlags:
    """A feature provider that fails on every read."""

    def enabled(self, feature: Any) -> bool:
        raise RuntimeError("feature provider unavailable")


async def test_a_failing_flag_provider_disables_cleanup_and_the_fire_proceeds(
    db_uri, store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.WARNING)
    env, earlier = _quota_env(db_uri, store)
    deps = replace(_deps(env), app_state=SimpleNamespace(feature_flags=_RaisingFlags()))

    # The fire runs to provisioning and does not raise. Cleanup is off, so the quota stays full.
    provisioned = await _fire_managed_task(env, store, monkeypatch, deps, earlier.host_id)

    assert provisioned == []
    assert env.launcher.provision_failures == 1
    assert env.launcher.terminated == []
    assert _kept(env, earlier)
    assert "scheduled_run_sandbox_cleanup gate failed" in caplog.text


# ── Pending state on satellites and parent, split databases ──────────────────


async def test_split_databases_retire_an_idle_offline_run(db_uri, store, tmp_path) -> None:
    conversation_db_uri = f"sqlite:///{tmp_path / 'conversations.db'}"
    env = _make_env(db_uri, store, _ControlledLauncher(), conversation_db_uri=conversation_db_uri)
    task = _task(store)
    host = _offline_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    _assert_retired(env, host, conversation)


async def test_split_databases_refuse_a_child_with_pending_input_in_the_conversation_database(
    db_uri, store, tmp_path
) -> None:
    """Pending input lives in the conversation database, where the child check reads it."""
    conversation_db_uri = f"sqlite:///{tmp_path / 'conversations.db'}"
    env = _make_env(db_uri, store, _ControlledLauncher(), conversation_db_uri=conversation_db_uri)
    task = _task(store)
    host = _offline_host(env)
    conversation = _session(env, host.host_id)
    _run(store, task, conversation, scheduled_at=1000)
    _queue_pending_input(env, _satellite(env, conversation, "child"))

    await fire_mod._free_earlier_run_sandboxes(_deps(env), task, _current_run(env, task).id)

    _assert_kept(env, host)
