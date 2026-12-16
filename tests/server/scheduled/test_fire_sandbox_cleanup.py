"""Freeing earlier runs' sandboxes before a new-mode managed fire provisions its own.

The claimed path uses the real scheduled-task store, so run listing and claims are the
production queries. The legacy path lists runs through a small store subclass.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from omnigent.entities import ScheduledTaskRun
from omnigent.server import managed_hosts
from omnigent.server.managed_hosts import ManagedLaunchTracker
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.dispatch_scheduler import StartupLease
from omnigent.server.scheduled.fire import ClaimedRunExecutor, FireDeps, build_on_fire
from omnigent.server.scheduled.schedule import continued_sandbox_host_id
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.scheduled.test_claimed_fire import (
    _AGENT_ID,
    _LEASE_SECONDS,
    _ConversationStore,
)
from tests.server.scheduled.test_fire import (
    FakeAgentStore,
    FakeHostStore,
    FakePermissionStore,
    FakeScheduledTaskStore,
    FakeStartupInputs,
    _drain,
    _FakeAgent,
    _FakeConversation,
    _FakeHost,
    _FakeSandboxConfig,
    _managed_sandbox_config,
    _task,
)
from tests.server.scheduled.test_scheduler import FakeClock


def _cid(name: str) -> str:
    """A conversation id in the store's 32-char hex form, derived from a readable name."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, name).hex


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    return store


@dataclass
class _ActiveConversation(_FakeConversation):
    """A fake session that also carries the ``updated_at`` the recency check reads."""

    updated_at: int = 0


class _Conversations(_ConversationStore):
    """Session bindings, live status, activity, and pending inputs for the cleanup to read."""

    def __init__(self) -> None:
        super().__init__()
        self.bound: dict[str, str | None] = {}
        self.live: dict[str, str] = {}
        self.updated_at: dict[str, int] = {}
        self.pending: dict[str, list[Any]] = {}
        self.cleared: list[str] = []

    def bind(self, name: str, host_id: str | None) -> None:
        self.bound[_cid(name)] = host_id
        # Idle for hours unless a test says otherwise.
        self.updated_at.setdefault(_cid(name), int(time.time()) - 4 * 3600)

    def get_conversation(self, conversation_id: str) -> Any:
        if conversation_id in self.bound:
            return _ActiveConversation(
                id=conversation_id,
                agent_id=_AGENT_ID,
                host_id=self.bound[conversation_id],
                live_status=self.live.get(conversation_id),
                updated_at=self.updated_at[conversation_id],
            )
        return super().get_conversation(conversation_id)

    def clear_host_binding(self, conversation_id: str, **kwargs: Any) -> None:
        if conversation_id in self.bound and self.bound[conversation_id] == kwargs.get(
            "expected_host_id"
        ):
            self.bound[conversation_id] = None
            self.cleared.append(conversation_id)

    def list_pending_inputs(self, conversation_id: str) -> list[Any]:
        return self.pending.get(conversation_id, [])


def _pending(status: str) -> Any:
    return SimpleNamespace(status=status)


def _sandbox_host(host_id: str, *, user_id: str | None = None) -> _FakeHost:
    return _FakeHost(
        host_id, user_id, sandbox_provider="agent_sandbox", sandbox_id=f"sb-{host_id}"
    )


def _deps(
    store: Any, conversations: Any, hosts: dict[str, _FakeHost], **overrides: Any
) -> FireDeps:
    return FireDeps(
        scheduled_task_store=store,
        agent_store=FakeAgentStore({_AGENT_ID: _FakeAgent(_AGENT_ID)}),
        conversation_store=conversations,
        permission_store=FakePermissionStore(),
        host_store=FakeHostStore(hosts),
        host_registry=None,
        sandbox_config=_managed_sandbox_config(),
        managed_launches=ManagedLaunchTracker(),
        startup_inputs=overrides.get("startup_inputs", FakeStartupInputs()),
        project_store=None,
        app_state=None,
    )


def _create_managed_task(store: SqlAlchemyScheduledTaskStore, *, session_mode: str = "new") -> Any:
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


async def _finish_claimed_run(
    store: SqlAlchemyScheduledTaskStore,
    task_id: str,
    *,
    host_id: str | None,
    conversation_id: str,
) -> ScheduledTaskRun:
    """Claim the task's next occurrence on *host_id* and finish it as a succeeded run."""
    task = store.get(task_id)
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
    await lease.attach_session(_cid(conversation_id))
    await lease.finish("running", conversation_id=_cid(conversation_id))
    store.update_run(run.id, status="succeeded", finished_at=int(clock.now()))
    return run


def _claim_current(store: SqlAlchemyScheduledTaskStore, task_id: str) -> tuple[Any, StartupLease]:
    """Claim the task's next occurrence as the run that fires now."""
    task = store.get(task_id)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=_LEASE_SECONDS,
    )
    assert run is not None
    return task, StartupLease(store, run, now=clock.now, lease_seconds=_LEASE_SECONDS)


@pytest.fixture
def terminated(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Records each sandbox teardown the fire starts, in order."""
    calls: list[dict[str, Any]] = []

    async def terminate(host: Any, host_store: Any, config: Any, **kwargs: Any) -> None:
        calls.append({"host_id": host.host_id, **kwargs})

    monkeypatch.setattr(managed_hosts, "terminate_managed_host", terminate)
    return calls


@pytest.fixture
def managed_sessions(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stubs the session-side managed launch, recording when the new sandbox starts."""
    events: dict[str, Any] = {"launches": []}

    async def launch(**kwargs: Any) -> None:
        events["launches"].append(kwargs["host_id"])

    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock(side_effect=launch))
    monkeypatch.setattr(sessions, "_ensure_runner_session_initialized", AsyncMock())
    monkeypatch.setattr(sessions, "_dispatch_session_event_to_runner", AsyncMock())
    monkeypatch.setattr(fire_mod, "_agent_revision", AsyncMock(return_value=None))
    return events


async def _fire_claimed(store, deps: FireDeps, task_id: str) -> tuple[Any, StartupLease]:
    task, lease = _claim_current(store, task_id)
    try:
        await ClaimedRunExecutor(deps).fire(task, lease)
    finally:
        await asyncio.gather(*list(sessions._managed_launch_tasks), return_exceptions=True)
    return task, lease


# ── Claimed path ─────────────────────────────────────────────────────────────


async def test_earlier_finished_sandboxes_are_freed_newest_first_before_the_new_launch(
    store, terminated, managed_sessions
) -> None:
    conversations = _Conversations()
    hosts = {}
    task = _create_managed_task(store)
    host_ids = [uuid.uuid4().hex for _ in range(3)]
    for index, host_id in enumerate(host_ids):
        conv_id = f"earlier-{index}"
        hosts[host_id] = _sandbox_host(host_id)
        conversations.bind(conv_id, host_id)
        await _finish_claimed_run(store, task.id, host_id=host_id, conversation_id=conv_id)

    deps = _deps(store, conversations, hosts)
    await _fire_claimed(store, deps, task.id)

    # Newest earlier run first, and every teardown before the new sandbox is launched.
    assert [call["host_id"] for call in terminated] == list(reversed(host_ids))
    assert all(call["keep_if_bound"] is True for call in terminated)
    assert len(managed_sessions["launches"]) == 1
    assert managed_sessions["launches"][0] not in host_ids
    assert sorted(conversations.cleared) == sorted(
        _cid(n) for n in ["earlier-0", "earlier-1", "earlier-2"]
    )


async def test_the_cap_limits_each_fire_to_ten_teardowns(
    store, terminated, managed_sessions
) -> None:
    conversations = _Conversations()
    hosts = {}
    task = _create_managed_task(store)
    host_ids = [uuid.uuid4().hex for _ in range(12)]
    for index, host_id in enumerate(host_ids):
        hosts[host_id] = _sandbox_host(host_id)
        conversations.bind(f"c-{index}", host_id)
        await _finish_claimed_run(store, task.id, host_id=host_id, conversation_id=f"c-{index}")

    await _fire_claimed(store, _deps(store, conversations, hosts), task.id)

    assert len(terminated) == fire_mod.SANDBOX_CLEANUP_MAX_TEARDOWNS == 10
    # The newest ten go first; the two oldest wait for later fires.
    assert [call["host_id"] for call in terminated] == list(reversed(host_ids))[:10]


async def test_runs_that_must_keep_their_sandbox_are_left_alone(
    store, terminated, managed_sessions
) -> None:
    conversations = _Conversations()
    hosts = {}
    task = _create_managed_task(store)

    def keep(run_id: str, conv_id: str, host_id: str, provider: bool = True) -> None:
        hosts[host_id] = _sandbox_host(host_id) if provider else _FakeHost(host_id, None)
        conversations.bind(conv_id, host_id)

    # Live: the session is running now.
    live_host = uuid.uuid4().hex
    keep("live", "conv-live", live_host)
    conversations.live[_cid("conv-live")] = "running"
    await _finish_claimed_run(store, task.id, host_id=live_host, conversation_id="conv-live")
    # Waiting on an approval or question counts as live too.
    waiting_host = uuid.uuid4().hex
    keep("waiting", "conv-waiting", waiting_host)
    conversations.live[_cid("conv-waiting")] = "waiting"
    await _finish_claimed_run(store, task.id, host_id=waiting_host, conversation_id="conv-waiting")
    # Pending input that has not been delivered.
    pending_host = uuid.uuid4().hex
    keep("pending", "conv-pending", pending_host)
    conversations.pending[_cid("conv-pending")] = [_pending("incomplete")]
    await _finish_claimed_run(store, task.id, host_id=pending_host, conversation_id="conv-pending")
    # A user's own host has no sandbox provider.
    user_host = uuid.uuid4().hex
    keep("user", "conv-user", user_host, provider=False)
    await _finish_claimed_run(store, task.id, host_id=user_host, conversation_id="conv-user")
    # The task's continue-mode sandbox is shared by every run of that task.
    continue_host = continued_sandbox_host_id(task.id, task.workspace_id)
    keep("continue", "conv-continue", continue_host)
    await _finish_claimed_run(
        store, task.id, host_id=continue_host, conversation_id="conv-continue"
    )
    # A run still in progress is not finished.
    unfinished_host = uuid.uuid4().hex
    keep("unfinished", "conv-unfinished", unfinished_host)
    task_now, lease = _claim_current(store, task.id)
    await lease.attach_session(_cid("conv-unfinished"))
    await lease.finish("running", conversation_id=_cid("conv-unfinished"))
    # Another task's run is never listed for this task.
    other = _create_managed_task(store)
    other_host = uuid.uuid4().hex
    hosts[other_host] = _sandbox_host(other_host)
    conversations.bind("conv-other", other_host)
    await _finish_claimed_run(store, other.id, host_id=other_host, conversation_id="conv-other")
    # A finished run whose sandbox is the one being used now is not a candidate.
    # A plain finished run is torn down, which proves the scan ran.
    freed_host = uuid.uuid4().hex
    hosts[freed_host] = _sandbox_host(freed_host)
    conversations.bind("conv-freed", freed_host)
    await _finish_claimed_run(store, task.id, host_id=freed_host, conversation_id="conv-freed")

    deps = _deps(store, conversations, hosts)
    await asyncio.gather(fire_mod._free_earlier_run_sandboxes(deps, task_now, lease.run.id))

    assert [call["host_id"] for call in terminated] == [freed_host]
    assert conversations.bound[_cid("conv-live")] == live_host
    assert conversations.bound[_cid("conv-waiting")] == waiting_host
    assert conversations.bound[_cid("conv-pending")] == pending_host
    assert conversations.bound[_cid("conv-user")] == user_host
    assert conversations.bound[_cid("conv-other")] == other_host


async def test_the_current_run_and_continue_mode_tasks_are_never_torn_down(
    store, terminated, managed_sessions
) -> None:
    conversations = _Conversations()
    hosts = {}
    continue_task = _create_managed_task(store, session_mode="continue")
    host_id = uuid.uuid4().hex
    hosts[host_id] = _sandbox_host(host_id)
    conversations.bind("conv-c", host_id)
    await _finish_claimed_run(store, continue_task.id, host_id=host_id, conversation_id="conv-c")

    deps = _deps(store, conversations, hosts)
    await fire_mod._free_earlier_run_sandboxes(deps, store.get(continue_task.id), "some-run")
    assert terminated == []

    # A new-mode task's current run is excluded even when it is finished.
    new_task = _create_managed_task(store)
    run = await _finish_claimed_run(store, new_task.id, host_id=host_id, conversation_id="conv-c")
    await fire_mod._free_earlier_run_sandboxes(deps, store.get(new_task.id), run.id)
    assert terminated == []


async def test_a_cleanup_failure_does_not_fail_the_fire(
    store, terminated, managed_sessions, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.ERROR)
    conversations = _Conversations()
    hosts = {}
    task = _create_managed_task(store)
    host_ids = [uuid.uuid4().hex, uuid.uuid4().hex]
    for index, host_id in enumerate(host_ids):
        hosts[host_id] = _sandbox_host(host_id)
        conversations.bind(f"f-{index}", host_id)
        await _finish_claimed_run(store, task.id, host_id=host_id, conversation_id=f"f-{index}")

    async def failing_terminate(host: Any, host_store: Any, config: Any, **kwargs: Any) -> None:
        raise RuntimeError("provider refused the teardown")

    monkeypatch.setattr(managed_hosts, "terminate_managed_host", failing_terminate)
    _task_now, lease = await _fire_claimed(store, _deps(store, conversations, hosts), task.id)

    assert len(managed_sessions["launches"]) == 1
    # The stub launch never binds a host, so the run fails for that reason, not the teardown.
    assert "provider refused" not in (store.get_run(lease.run.id).error or "")
    assert "could not free earlier sandboxes" in caplog.text


async def test_the_cleanup_budget_bounds_how_long_a_fire_waits(
    store, terminated, managed_sessions, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(fire_mod, "SANDBOX_CLEANUP_BUDGET_S", 0.05)
    conversations = _Conversations()
    hosts = {}
    task = _create_managed_task(store)
    host_ids = [uuid.uuid4().hex for _ in range(3)]
    for index, host_id in enumerate(host_ids):
        hosts[host_id] = _sandbox_host(host_id)
        conversations.bind(f"b-{index}", host_id)
        await _finish_claimed_run(store, task.id, host_id=host_id, conversation_id=f"b-{index}")

    async def slow_terminate(host: Any, host_store: Any, config: Any, **kwargs: Any) -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(managed_hosts, "terminate_managed_host", slow_terminate)
    await asyncio.wait_for(_fire_claimed(store, _deps(store, conversations, hosts), task.id), 5)

    assert len(managed_sessions["launches"]) == 1
    assert "ran out of its sandbox cleanup budget" in caplog.text


# ── Legacy timer path ────────────────────────────────────────────────────────


class _ListingStore(FakeScheduledTaskStore):
    """Lists the runs a test seeds, newest first, as the real store does."""

    def __init__(self, rows: dict[str, Any], runs: list[ScheduledTaskRun]) -> None:
        super().__init__(rows=rows)
        self.listed = sorted(runs, key=lambda run: run.scheduled_at, reverse=True)

    def list_runs(self, scheduled_task_id: str, *, limit: int = 100, **_: Any) -> Any:
        return self.listed[:limit], None


class _LegacyConversations(_Conversations):
    def create_conversation(self, **kwargs: Any) -> _FakeConversation:
        conv_id = uuid.uuid4().hex
        self.bound[conv_id] = None
        return _FakeConversation(id=conv_id, agent_id=_AGENT_ID)


def _run(run_id: str, scheduled_at: int, conversation_id: str | None, status: str = "succeeded"):
    return ScheduledTaskRun(
        id=run_id,
        scheduled_task_id="task_1",
        status=status,
        scheduled_at=scheduled_at,
        conversation_id=_cid(conversation_id) if conversation_id else None,
    )


async def test_legacy_fire_frees_earlier_sandboxes_through_their_session_binding(
    terminated, monkeypatch
) -> None:
    conversations = _LegacyConversations()
    hosts = {}
    runs = []
    expected = []
    for index in range(3):
        host_id = f"legacy-host-{index}"
        hosts[host_id] = _sandbox_host(host_id)
        conversations.bind(f"legacy-conv-{index}", host_id)
        runs.append(_run(f"run-{index}", 1_000 + index, f"legacy-conv-{index}"))
        expected.append(host_id)
    # A user's own host bound to an earlier session is never touched.
    hosts["user-laptop"] = _FakeHost("user-laptop", None)
    conversations.bind("legacy-conv-laptop", "user-laptop")
    runs.append(_run("run-laptop", 1_010, "legacy-conv-laptop"))
    # A run that is still running is not finished.
    hosts["still-running"] = _sandbox_host("still-running")
    conversations.bind("legacy-conv-running", "still-running")
    runs.append(_run("run-running", 1_011, "legacy-conv-running", status="running"))

    store = _ListingStore(
        rows={
            "task_1": _task(
                execution_target="managed_sandbox",
                host_id=None,
                workspace=None,
                agent_id=_AGENT_ID,
            )
        },
        runs=runs,
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv.id)

    deps = _deps(store, conversations, hosts)
    deps = FireDeps(**{**deps.__dict__, "sandbox_config": _FakeSandboxConfig()})
    on_fire = build_on_fire(deps, launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert [call["host_id"] for call in terminated] == list(reversed(expected))
    assert launched and len(launched) == 1
    assert store.runs[0]["status"] == "running"


async def test_legacy_fire_leaves_a_session_with_a_live_run_alone(terminated) -> None:
    conversations = _LegacyConversations()
    hosts = {"busy-host": _sandbox_host("busy-host")}
    conversations.bind("busy-conv", "busy-host")
    conversations.live[_cid("busy-conv")] = "running"
    store = _ListingStore(
        rows={
            "task_1": _task(
                execution_target="managed_sandbox",
                host_id=None,
                workspace=None,
                agent_id=_AGENT_ID,
            )
        },
        runs=[_run("run-busy", 1_000, "busy-conv")],
    )

    async def _launch(conv: Any, task: Any) -> None:
        return None

    deps = FireDeps(
        **{
            **_deps(store, conversations, hosts).__dict__,
            "sandbox_config": _FakeSandboxConfig(),
        }
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    assert terminated == []
    assert conversations.bound[_cid("busy-conv")] == "busy-host"


async def test_legacy_cleanup_failure_still_fires(monkeypatch, caplog) -> None:
    caplog.set_level(logging.ERROR)
    conversations = _LegacyConversations()
    hosts = {"legacy-err": _sandbox_host("legacy-err")}
    conversations.bind("legacy-err-conv", "legacy-err")
    store = _ListingStore(
        rows={
            "task_1": _task(
                execution_target="managed_sandbox",
                host_id=None,
                workspace=None,
                agent_id=_AGENT_ID,
            )
        },
        runs=[_run("run-err", 1_000, "legacy-err-conv")],
    )

    async def failing_terminate(host: Any, host_store: Any, config: Any, **kwargs: Any) -> None:
        raise RuntimeError("provider refused the teardown")

    monkeypatch.setattr(managed_hosts, "terminate_managed_host", failing_terminate)
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv.id)

    deps = FireDeps(
        **{
            **_deps(store, conversations, hosts).__dict__,
            "sandbox_config": _FakeSandboxConfig(),
        }
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    assert len(launched) == 1
    assert "could not free earlier sandboxes" in caplog.text


# ── Live and recent-activity checks ──────────────────────────────────────────


async def test_a_session_updated_within_the_grace_window_keeps_its_sandbox(
    store, terminated, managed_sessions
) -> None:
    conversations = _Conversations()
    task = _create_managed_task(store)
    recent_host, idle_host = uuid.uuid4().hex, uuid.uuid4().hex
    hosts = {recent_host: _sandbox_host(recent_host), idle_host: _sandbox_host(idle_host)}
    conversations.bind("recent", recent_host)
    conversations.updated_at[_cid("recent")] = int(time.time()) - 60
    conversations.bind("idle", idle_host)
    conversations.updated_at[_cid("idle")] = int(time.time()) - 3600
    await _finish_claimed_run(store, task.id, host_id=recent_host, conversation_id="recent")
    await _finish_claimed_run(store, task.id, host_id=idle_host, conversation_id="idle")

    await _fire_claimed(store, _deps(store, conversations, hosts), task.id)

    # Only the session idle past the grace window is torn down.
    assert [call["host_id"] for call in terminated] == [idle_host]
    assert conversations.bound[_cid("recent")] == recent_host


async def test_a_stale_idle_cache_does_not_hide_a_stored_running_status(
    store, terminated, managed_sessions, monkeypatch
) -> None:
    conversations = _Conversations()
    task = _create_managed_task(store)
    host_id = uuid.uuid4().hex
    hosts = {host_id: _sandbox_host(host_id)}
    conversations.bind("replica-stale", host_id)
    conversations.live[_cid("replica-stale")] = "running"
    monkeypatch.setitem(_session_status_cache, _cid("replica-stale"), "idle")
    await _finish_claimed_run(store, task.id, host_id=host_id, conversation_id="replica-stale")

    await _fire_claimed(store, _deps(store, conversations, hosts), task.id)

    assert terminated == []
    assert conversations.bound[_cid("replica-stale")] == host_id
