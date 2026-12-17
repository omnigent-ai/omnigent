"""Scheduled tasks preserve timing/history while live gates bound reconnect waiting.

Exercises boot-load from ``list_active_all_workspaces()``, per-task arming, the
injected ``on_fire`` seam, SKIP overlap policy, the misfire grace window, and the
``add``/``update``/``remove`` CRUD sync methods.

Timing is fully controllable: a fake clock supplies "now", and a fake timer
records armed delays and lets the test fire them manually — no wall-clock
sleeps.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace

import pytest

from omnigent.server.scheduled.scheduler import (
    MISFIRE_GRACE_TIME_S,
    ScheduledTaskScheduler,
)
from tests.budgets import budget


@dataclass
class _FakeTask:
    """The slice of ``ScheduledTask`` the scheduler reads.

    Keep scheduler tests independent of unrelated persisted entity fields.
    """

    id: str
    rrule: str
    timezone: str
    state: str
    workspace_id: int = 0
    session_mode: str = "new"
    execution_target: str = "connected_host"
    kind: str = "automation"
    trigger_config: dict[str, object] | None = None


# ── Fakes ────────────────────────────────────────────────────────────────────


class FakeClock:
    """A monotonic-ish wall clock the test advances by hand.

    ``now()`` returns epoch seconds (float); the scheduler reads it for both
    scheduling math (via its tz-aware datetime) and misfire checks.
    """

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self._t = start

    def now(self) -> float:
        return self._t

    def advance(self, seconds: float) -> None:
        self._t += seconds


@dataclass
class FakeTimer:
    """One armed callback recorded by :class:`FakeScheduleSeam`."""

    delay: float
    callback: object
    cancelled: bool = False


class FakeScheduleSeam:
    """Stands in for ``loop.call_later``. Records armed timers so the test can
    inspect delays and fire them deterministically."""

    def __init__(self) -> None:
        self.timers: list[FakeTimer] = []

    def __call__(self, delay: float, callback: object) -> FakeTimer:
        timer = FakeTimer(delay=delay, callback=callback)
        self.timers.append(timer)
        return timer

    @staticmethod
    def cancel(timer: FakeTimer) -> None:
        timer.cancelled = True

    def live(self) -> list[FakeTimer]:
        return [t for t in self.timers if not t.cancelled]

    async def fire_latest(self) -> None:
        """Invoke the most-recently armed live timer's callback."""
        timer = self.live()[-1]
        timer.cancelled = True
        result = timer.callback()  # type: ignore[operator]
        if asyncio.iscoroutine(result):
            await result


class FakeStore:
    """Minimal stand-in exposing only scheduler store methods."""

    def __init__(self, tasks: list[_FakeTask]) -> None:
        self._tasks = {t.id: t for t in tasks}

    def list_active_all_workspaces(self) -> list[_FakeTask]:
        return [t for t in self._tasks.values() if t.state == "active"]

    def get(self, task_id: str):
        return self._tasks.get(task_id)


def _task(
    task_id: str = "task-1",
    rrule: str = "FREQ=HOURLY",
    timezone: str = "UTC",
    state: str = "active",
    workspace_id: int = 0,
) -> _FakeTask:
    return _FakeTask(
        id=task_id,
        rrule=rrule,
        timezone=timezone,
        state=state,
        workspace_id=workspace_id,
    )


@dataclass
class FiredRecord:
    """Records calls to the injected on_fire callback."""

    calls: list[tuple[int, str]] = field(default_factory=list)

    async def on_fire(self, workspace_id: int, scheduled_task_id: str) -> None:
        self.calls.append((workspace_id, scheduled_task_id))


def _make(
    tasks: list[_FakeTask],
    fired: FiredRecord | None = None,
    clock: FakeClock | None = None,
    seam: FakeScheduleSeam | None = None,
    on_fire=None,
) -> tuple[ScheduledTaskScheduler, FakeClock, FakeScheduleSeam, FiredRecord]:
    fired = fired or FiredRecord()
    clock = clock or FakeClock()
    seam = seam or FakeScheduleSeam()
    scheduler = ScheduledTaskScheduler(
        store=FakeStore(tasks),
        on_fire=on_fire or fired.on_fire,
        now=clock.now,
        schedule_call=seam,
        cancel_call=seam.cancel,
    )
    return scheduler, clock, seam, fired


# ── boot load ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rule", ["FREQ=HOURLY", "FREQ=MINUTELY;INTERVAL=60", "FREQ=SECONDLY;INTERVAL=3600"]
)
async def test_start_arms_one_timer_per_active_task(rule: str) -> None:
    scheduler, _clock, seam, _fired = _make([_task("a", rule), _task("b", rule)])
    await scheduler.start()
    assert scheduler.job_count == 2
    assert len(seam.live()) == 2
    assert scheduler.next_run_at("a") is not None
    assert all(0 < timer.delay <= 3600 for timer in seam.live())


async def test_start_is_idempotent() -> None:
    # A second start() while already started must be a no-op: no duplicate
    # timers layered on top, and no re-load of the store.
    scheduler, _clock, seam, _fired = _make([_task("a"), _task("b")])
    await scheduler.start()
    jobs_after_first = scheduler.job_count
    timers_after_first = len(seam.timers)
    live_after_first = len(seam.live())

    await scheduler.start()  # second call — should do nothing

    assert scheduler.job_count == jobs_after_first == 2
    assert len(seam.timers) == timers_after_first  # no new timers armed
    assert len(seam.live()) == live_after_first == 2

    # stop() clears _started, so a subsequent start() re-arms cleanly.
    scheduler.stop()
    assert scheduler.job_count == 0
    await scheduler.start()
    assert scheduler.job_count == 2


async def test_start_skips_paused_tasks() -> None:
    scheduler, _clock, _seam, _fired = _make(
        [_task("a", state="active"), _task("b", state="paused")]
    )
    await scheduler.start()
    assert scheduler.job_count == 1


async def test_start_leaves_agent_timers_to_the_database_scheduler() -> None:
    # An hourly timer passes the legacy rule check, but only the database scheduler fires one.
    timer = _FakeTask(
        id="timer",
        rrule="FREQ=SECONDLY;INTERVAL=3600",
        timezone="UTC",
        state="active",
        kind="timer",
    )
    scheduler, _clock, _seam, _fired = _make([_task("a"), timer])
    await scheduler.start()
    assert scheduler.job_count == 1
    assert scheduler.next_run_at("timer") is None


async def test_start_skips_bad_rrule_without_crashing() -> None:
    scheduler, _clock, _seam, _fired = _make(
        [_task("good", "FREQ=HOURLY"), _task("bad", "not an rrule")]
    )
    await scheduler.start()
    assert scheduler.job_count == 1
    assert scheduler.next_run_at("good") is not None
    assert scheduler.next_run_at("bad") is None


# ── firing ───────────────────────────────────────────────────────────────────


async def test_fire_invokes_on_fire_callback() -> None:
    scheduler, _clock, seam, fired = _make([_task("a", workspace_id=42)])
    await scheduler.start()
    await seam.fire_latest()
    assert fired.calls == [(42, "a")]


async def test_rearms_after_firing() -> None:
    scheduler, _clock, seam, _fired = _make([_task("a")])
    await scheduler.start()
    armed_before = len(seam.timers)
    await seam.fire_latest()
    # A fresh timer is armed for the next occurrence.
    assert len(seam.live()) == 1
    assert len(seam.timers) == armed_before + 1


# ── overlap SKIP ─────────────────────────────────────────────────────────────


async def test_overlapping_fire_is_skipped() -> None:
    # A slow on_fire that we can hold open while a second tick arrives.
    gate = asyncio.Event()
    calls: list[tuple[int, str]] = []

    async def slow_on_fire(workspace_id: int, task_id: str) -> None:
        calls.append((workspace_id, task_id))
        await gate.wait()

    scheduler, _clock, seam, _fired = _make([_task("a")], on_fire=slow_on_fire)
    await scheduler.start()

    first_timer = seam.live()[-1]
    first = asyncio.create_task(_fire_timer(first_timer))
    await asyncio.sleep(0)  # let slow_on_fire start and mark running

    # A second tick while the first is still running must be skipped.
    await scheduler.fire("a")
    assert calls == [(0, "a")]  # not fired twice

    gate.set()
    await first


# ── misfire grace ────────────────────────────────────────────────────────────


async def test_misfire_beyond_grace_is_skipped() -> None:
    scheduler, clock, seam, fired = _make([_task("a")])
    await scheduler.start()
    # The first fire is armed an hour out; jump the clock well past that
    # scheduled time + grace, then fire.
    clock.advance(3600 + MISFIRE_GRACE_TIME_S + 60)
    await seam.fire_latest()
    assert fired.calls == []  # dropped as a misfire
    # Still re-arms for the future.
    assert len(seam.live()) == 1


async def test_fire_within_grace_runs() -> None:
    scheduler, clock, seam, fired = _make([_task("a")])
    await scheduler.start()
    clock.advance(MISFIRE_GRACE_TIME_S - 1)
    await seam.fire_latest()
    assert fired.calls == [(0, "a")]


# ── CRUD sync ────────────────────────────────────────────────────────────────


async def test_add_registers_active_task() -> None:
    scheduler, _clock, _seam, _fired = _make([])
    await scheduler.start()
    assert scheduler.job_count == 0
    scheduler.add(_task("new"))
    assert scheduler.job_count == 1


async def test_add_ignores_paused_task() -> None:
    scheduler, _clock, _seam, _fired = _make([])
    await scheduler.start()
    scheduler.add(_task("p", state="paused"))
    assert scheduler.job_count == 0


async def test_remove_cancels_timer() -> None:
    scheduler, _clock, seam, _fired = _make([_task("a")])
    await scheduler.start()
    scheduler.remove("a")
    assert scheduler.job_count == 0
    assert len(seam.live()) == 0


async def test_update_reschedules() -> None:
    scheduler, _clock, _seam, _fired = _make([_task("a", "FREQ=HOURLY")])
    await scheduler.start()
    before = scheduler.next_run_at("a")
    scheduler.update(replace(scheduler_task_of(scheduler, "a"), rrule="FREQ=DAILY;BYHOUR=0"))
    after = scheduler.next_run_at("a")
    assert before != after
    assert scheduler.job_count == 1


async def test_update_removes_when_paused() -> None:
    scheduler, _clock, _seam, _fired = _make([_task("a")])
    await scheduler.start()
    scheduler.update(_task("a", state="paused"))
    assert scheduler.job_count == 0


# ── stop ─────────────────────────────────────────────────────────────────────


async def test_stop_cancels_all_timers() -> None:
    scheduler, _clock, seam, _fired = _make([_task("a"), _task("b")])
    await scheduler.start()
    scheduler.stop()
    assert scheduler.job_count == 0
    assert len(seam.live()) == 0


async def test_on_fire_exception_does_not_break_rearm() -> None:
    async def boom(workspace_id: int, task_id: str) -> None:
        raise RuntimeError("fire failed")

    scheduler, _clock, seam, _fired = _make([_task("a")], on_fire=boom)
    await scheduler.start()
    await seam.fire_latest()  # must not raise
    assert len(seam.live()) == 1  # re-armed despite the error


async def test_rearm_work_limit_clears_next_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    scheduler, clock, seam, fired = _make([_task("a")])
    await scheduler.start()
    clock.advance(seam.live()[0].delay)
    monkeypatch.setattr("omnigent.server.scheduled.rrule._MAX_SEARCH_STEPS", 0)
    await seam.fire_latest()
    assert fired.calls == [(0, "a")]
    assert scheduler.next_run_at("a") is None
    assert seam.live() == []
    assert "task a stopped" in caplog.text
    assert "work limit" in caplog.text


async def test_inactive_fire_does_not_remove_a_replacement_timer() -> None:
    reached, resume = asyncio.Event(), asyncio.Event()

    async def on_fire(workspace_id, task_id):
        reached.set()
        await resume.wait()
        return False

    scheduler, _clock, seam, _fired = _make([_task("a")], on_fire=on_fire)
    await scheduler.start()
    firing = asyncio.create_task(seam.fire_latest())
    try:
        await reached.wait()
        scheduler.update(_task("a", rrule="FREQ=DAILY"))
    finally:
        resume.set()
        await firing
    assert scheduler.job_count == 1
    assert len(seam.live()) == 1


# ── helpers ──────────────────────────────────────────────────────────────────


async def _fire_timer(timer) -> None:
    timer.cancelled = True
    result = timer.callback()
    if asyncio.iscoroutine(result):
        await result


def scheduler_task_of(scheduler: ScheduledTaskScheduler, task_id: str) -> _FakeTask:
    """Reach into the fake store to get the seed task for update tests."""
    return scheduler._store.get(task_id)  # type: ignore[attr-defined]


@pytest.mark.parametrize("mutation", ["create", "edit", "resume", "pause", "delete", "stop"])
async def test_startup_snapshot_preserves_changes_during_load(monkeypatch, mutation):
    from threading import Event

    original = _task("changed", state="paused" if mutation == "resume" else "active")
    scheduler, _clock, timers, _fired = _make([original, _task("untouched")])
    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    load = scheduler._store.list_active_all_workspaces

    def snapshot_then_wait():
        snapshot = load()
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10), "Startup snapshot was never released"
        return snapshot

    monkeypatch.setattr(scheduler._store, "list_active_all_workspaces", snapshot_then_wait)
    startup = asyncio.create_task(scheduler.start())
    target = "new" if mutation == "create" else "changed"
    try:
        await asyncio.wait_for(entered.wait(), 10)
        if mutation == "create":
            scheduler.add(_task(target))
        elif mutation in ("edit", "resume"):
            scheduler.update(
                replace(
                    original, state="active", rrule="FREQ=DAILY;BYHOUR=9", timezone="Asia/Tokyo"
                )
            )
        elif mutation == "pause":
            scheduler.update(replace(original, state="paused"))
        elif mutation == "delete":
            scheduler.remove(target)
        else:
            scheduler.stop()
        expected = scheduler.next_run_at(target)
    finally:
        release.set()
        await startup
    try:
        assert scheduler.next_run_at(target) == expected
        assert (expected is not None) == (mutation in ("create", "edit", "resume"))
        assert scheduler.is_started == (mutation != "stop")
        assert (scheduler.next_run_at("untouched") is not None) == (mutation != "stop")
        assert len(timers.live()) == scheduler.job_count
    finally:
        scheduler.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_target", ["connected_host", "managed_sandbox"])
@pytest.mark.parametrize("session_mode", ["new", "continue"])
async def test_ten_minute_timer_by_execution(execution_target, session_mode):
    task = replace(
        _task("ten_minutes", "FREQ=MINUTELY;INTERVAL=10"),
        session_mode=session_mode,
        execution_target=execution_target,
    )
    scheduler, clock, seam, fired = _make([task])
    await scheduler.start()
    try:
        assert seam.live()
        assert 0 < seam.live()[-1].delay <= 600
        clock.advance(seam.live()[-1].delay)
        await seam.fire_latest()
        assert fired.calls == [(0, task.id)]
        assert seam.live()[-1].delay == 600
    finally:
        scheduler.stop()


def _task_stacks(tasks: list[asyncio.Task]) -> str:
    """Render each task's name, done state and innermost suspended frames."""
    blocks = []
    for task in tasks:
        frames = [
            f"    {frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}"
            for frame in task.get_stack()[-15:]
        ]
        blocks.append(
            f"- {task.get_name()} done={task.done()}\n" + "\n".join(frames or ["    (no frames)"])
        )
    return "\n".join(blocks) if blocks else "  (none)"


def _fire_state(fire: asyncio.Task | None) -> str:
    """Report a fire task's done and cancelled flags, or that it never started."""
    if fire is None:
        return "none"
    return f"done={fire.done()} cancelled={fire.cancelled()}"


def _describe_grid_state(
    *,
    scenario: str,
    store,
    task_id: str,
    clock: FakeClock,
    timers: FakeScheduleSeam,
    checked_clock: asyncio.Event,
    launch_frames: list,
    scheduled_fire: asyncio.Task | None,
    manual_fire: asyncio.Task | None,
) -> str:
    """Summarize the lifecycle grid's runs, clocks, fake timers and live fire tasks."""
    from omnigent.server.scheduled import fire as fire_module

    rows, _ = store.list_runs(task_id)
    return "\n".join(
        [
            f"scenario={scenario} checked_clock={checked_clock.is_set()} "
            f"fake_clock_now={clock.now()!r}",
            "runs (status, error_code, scheduled_at, fired_at): "
            + repr([(r.status, r.error_code, r.scheduled_at, r.fired_at) for r in rows]),
            f"launch_frames={len(launch_frames)} "
            f"scheduled_fire={_fire_state(scheduled_fire)} manual_fire={_fire_state(manual_fire)}",
            f"fake_timers_live (delays)={[timer.delay for timer in timers.live()]}",
            "fire_module._PENDING_FIRES:",
            _task_stacks(list(fire_module._PENDING_FIRES)),
            "asyncio.all_tasks():",
            _task_stacks(
                [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            ),
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "reconnect",
        "gate_off",
        "refused_then_reconnect",
        "offline",
        "missed",
        "reporter_failure",
        "reporter_delay",
        "accounting_during_wait",
        "host_reads",
        "host_reads_reconnect",
        "run_now",
        "run_now_claimed",
        "gone",
        "paused",
        "changed_prompt",
        "changed_schedule",
        "changed_host",
    ],
)
async def test_host_reconnect_and_missed_run_history(
    db_uri, tmp_path, monkeypatch, runtime_init, caplog, scenario
):
    # This lifecycle grid catches timing and duplicate-history bugs that isolated checks miss.
    import contextlib
    import json
    import uuid
    from types import SimpleNamespace

    from omnigent.db.utils import builtin_agent_id
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import _ensure_default_native_agents
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.scheduled import fire as fire_module
    from omnigent.server.scheduled.dispatch_scheduler import StartupLease
    from omnigent.server.scheduled.schedule import manual_trigger_key
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests._helpers.polling import poll_until_async
    from tests.server.test_host_registry import FakeWebSocket, _make_hello

    store = SqlAlchemyScheduledTaskStore(db_uri)
    hosts = HostStore(db_uri)
    registry = HostRegistry()
    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
    _ensure_default_native_agents(agents, artifacts, cache)
    host_id = uuid.uuid4().hex
    hosts.upsert_on_connect(host_id, "scheduled-host", "local")
    conn = registry.register(host_id, FakeWebSocket(), _make_hello(), owner="local")
    registry.deregister(host_id, conn=conn)
    hosts.set_offline(host_id)
    task = store.create(
        uuid.uuid4().hex,
        "hourly check",
        "Check the queue",
        "FREQ=HOURLY",
        None,
        builtin_agent_id(CODEX_NATIVE_AGENT_NAME),
        "UTC",
        host_id=host_id,
        workspace="/repo",
    )
    clock = FakeClock(task.created_at)
    monkeypatch.setattr(
        "omnigent.stores.scheduled_task_store.sqlalchemy_store.now_epoch",
        lambda: task.created_at,
    )
    task = store.update(task.id, name="hourly queue check")
    checked_clock = asyncio.Event()

    def monotonic():
        checked_clock.set()
        return clock.now()

    monkeypatch.setattr(fire_module, "time", SimpleNamespace(time=clock.now, monotonic=monotonic))
    deps = fire_module.FireDeps(
        scheduled_task_store=store,
        agent_store=agents,
        conversation_store=SqlAlchemyConversationStore(db_uri),
        permission_store=None,
        host_store=hosts,
        host_registry=registry,
        artifact_store=artifacts,
        agent_cache=cache,
        app_state=SimpleNamespace(
            feature_flags=resolve_feature_flags(
                {"OMNIGENT_FEATURES": "" if scenario == "gate_off" else "serving_capacity"}
            )
        ),
    )
    deps.host_reconnect_grace_s = 180
    timers = FakeScheduleSeam()
    missed_callback = fire_module.build_on_missed(deps) if scenario == "missed" else None
    if scenario in {"reporter_failure", "reporter_delay"}:
        neighbor = store.create(
            uuid.uuid4().hex,
            "another hourly check",
            "Check another queue",
            "FREQ=HOURLY",
            None,
            task.agent_id,
            "UTC",
            host_id=host_id,
            workspace="/repo",
        )
        report_missed = fire_module.build_on_missed(deps)

        async def missed_callback(snapshot, observed_at):
            if snapshot.id == task.id:
                raise RuntimeError("history storage unavailable")
            await report_missed(snapshot, observed_at)

    if scenario == "reporter_delay":
        from datetime import UTC, datetime
        from zoneinfo import ZoneInfo

        from omnigent.server.scheduled.rrule import get_next_fire_time

        clock.advance(7200)
        occurrence = get_next_fire_time(
            task.rrule, datetime.fromtimestamp(clock.now(), UTC), ZoneInfo("UTC")
        )
        due = occurrence.timestamp()
        clock.advance(due - clock.now() - 0.1)
        observed_at = int(clock.now())
        observations = []

        report_missed = fire_module.build_on_missed(deps)
        monkeypatch.setattr(
            "omnigent.stores.scheduled_task_store.sqlalchemy_store.now_epoch",
            lambda: int(clock.now()),
        )

        async def missed_callback(*observation):
            observations.append(observation[-1])
            if len(observations) == 1:
                jobs = list(engine._jobs.values())
                assert len(jobs) == 2 and all(job.next_run_epoch == due for job in jobs)
                clock.advance(0.2)
                for job in jobs:
                    await _fire_timer(job.timer)
                await asyncio.gather(*list(fire_module._PENDING_FIRES))
                assert all(len(store.list_runs(row.id)[0]) == 1 for row in (task, neighbor))
            await report_missed(*observation)

    scheduler_options = {"on_missed": missed_callback} if missed_callback else {}

    def scheduler():
        return ScheduledTaskScheduler(
            store,
            fire_module.build_on_fire(deps),
            now=clock.now,
            schedule_call=timers,
            cancel_call=timers.cancel,
            **scheduler_options,
        )

    if scenario in {"host_reads", "host_reads_reconnect"}:
        # Offline registrations must not make an online fire read more host rows.
        for index in range(64):
            hosts.upsert_on_connect(uuid.uuid4().hex, f"offline-host-{index}", "local")
        task = store.update(task.id, host_id=None)
        if scenario == "host_reads":
            hosts.upsert_on_connect(host_id, "scheduled-host", "local")
            conn = registry.register(host_id, FakeWebSocket(), _make_hello(), owner="local")
    refused_host_id = None
    if scenario == "refused_then_reconnect":
        # A live connection is not ready until its durable host record is eligible.
        task = store.update(task.id, host_id=None)
        refused_host_id = uuid.uuid4().hex
        hosts.reserve_sandbox_host(
            host_id=refused_host_id,
            name="ordinary-sign-in-sandbox",
            user_id="local",
            provider="modal",
        )
        hosts.upsert_on_connect(refused_host_id, "ordinary-sign-in-sandbox", "local")
        registry.register(refused_host_id, FakeWebSocket(), _make_hello(), owner="local")
        assert not registry.get(refused_host_id).registered_with_managed_token
    engine = scheduler()
    if scenario == "reporter_delay":
        # A newer run must not erase the outage while another task's report is delayed.
        deps.host_reconnect_grace_s = 0
        try:
            await engine.start()
            assert observations == [observed_at, observed_at]
            for row in (task, neighbor):
                runs = store.list_runs(row.id)[0]
                missed = [run for run in runs if run.error_code == "schedule_missed"]
                fired = [run for run in runs if run.error_code == "host_offline"]
                assert len(missed) == 1, "A newer occurrence hid the preceding outage"
                assert len(fired) == 1 and fired[0].scheduled_at == due
                assert missed[0].scheduled_at < observed_at < fired[0].scheduled_at
            engine.stop()
            engine = scheduler()
            await engine.start()
            assert all(len(store.list_runs(row.id)[0]) == 2 for row in (task, neighbor))
        finally:
            engine.stop()
        return
    if scenario == "reporter_failure":
        # Reporting faults must not disable this task or its neighbors at startup or misfire.
        clock.advance(7200)
        try:
            await engine.start()
            assert engine.is_started and engine.job_count == 2
            assert len(timers.live()) == 2
            job = engine._jobs[(task.workspace_id, task.id)]
            clock.advance(job.next_run_epoch - clock.now() + MISFIRE_GRACE_TIME_S + 1)
            await job.timer.callback()
            assert engine.job_count == 2 and job.timer is not None
            assert job.next_run_epoch > clock.now()
            assert task.id in caplog.text and "history storage unavailable" in caplog.text
        finally:
            engine.stop()
        return
    if scenario == "missed":
        clock.advance(7200)
        # Repeat startup, including a fresh scheduler, against the same durable history.
        await engine.start()
        await engine.start()
        engine.stop()
        engine = scheduler()
        await engine.start()
        rows, _ = store.list_runs(task.id)
        assert len(rows) == 1
        assert rows[0].error_code == "schedule_missed"
        assert rows[0].conversation_id is None and rows[0].fired_at is None
        assert "No catch-up run was launched" in rows[0].error
        assert not fire_module._PENDING_FIRES
        engine.stop()
        return

    await engine.start()
    due = engine._jobs[(task.workspace_id, task.id)].next_run_epoch
    clock.advance(due - clock.now())
    launch_frames = []

    async def host_peer():
        while True:
            outbound = await conn.outbound_queue.get()
            if outbound is None:
                return
            frame = json.loads(outbound.data)
            if frame["kind"] == "host.stat":
                conn.pending_stats[frame["request_id"]].set_result(
                    {
                        "status": "ok",
                        "exists": True,
                        "type": "directory",
                        "canonical_path": "/repo",
                    }
                )
            elif frame["kind"] == "host.launch_runner":
                launch_frames.append(frame)
                return

    peer = None
    manual_fire = None
    scheduled_fire = None

    def grid_state() -> str:
        return _describe_grid_state(
            scenario=scenario,
            store=store,
            task_id=task.id,
            clock=clock,
            timers=timers,
            checked_clock=checked_clock,
            launch_frames=launch_frames,
            scheduled_fire=scheduled_fire,
            manual_fire=manual_fire,
        )

    async def poll_grid(label: str, predicate, *, timeout_s: float) -> None:
        # A timed-out wait names the step and dumps the state that explains it.
        started = time.monotonic()
        try:
            await poll_until_async(predicate, timeout_s=timeout_s, interval_s=0.01)
        except AssertionError as error:
            elapsed = time.monotonic() - started
            raise AssertionError(
                f"{label}: {error} (waited {elapsed:.2f}s wall, budget {timeout_s:g}s)\n"
                f"{grid_state()}"
            ) from error

    capture = contextlib.ExitStack()
    try:
        if scenario == "gate_off":
            # The real run must fail offline without reconnect reads or a grace timer.
            from tests._helpers.statements import recorded_statements
            from tests.server.scheduled.test_fire import _drain

            with recorded_statements(db_uri) as reconnect_statements:
                assert (
                    await asyncio.wait_for(
                        fire_module._await_host_reconnect(deps, task), timeout=budget(0.25)
                    )
                    is None
                )
            assert reconnect_statements == []
            with recorded_statements(db_uri) as statements:
                await fire_module.build_on_fire(deps)(task.workspace_id, task.id)
                try:
                    await asyncio.wait_for(_drain(), timeout=budget(1))
                except TimeoutError as error:
                    raise AssertionError(
                        f"gate_off: the offline fire did not drain within budget {budget(1):g}s\n"
                        f"{grid_state()}"
                    ) from error
            assert not checked_clock.is_set()
            # Pinned-host authorization requires one read.
            assert len([sql for sql in statements if "from hosts" in sql.lower()]) == 1
            rows, _ = store.list_runs(task.id)
            assert len(rows) == 1 and rows[0].error_code == "host_offline"
            assert rows[0].status == "failed" and rows[0].conversation_id is None
            return
        if scenario in {"run_now", "run_now_claimed"}:
            # Manual runs must fail promptly while scheduled runs retain their grace.
            if scenario == "run_now":
                await fire_module.build_run_now(deps)(task.workspace_id, task.id)
            else:
                store.configure_dispatch(True)
                run = store.request_manual_run(
                    task,
                    now=int(clock.now()),
                    trigger_key=manual_trigger_key(),
                    host_id=host_id,
                )
                claimed_task, run = store.claim_pending_run(
                    run,
                    now=int(clock.now()),
                    lease_seconds=120,
                )
                lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
                manual_fire = asyncio.create_task(
                    fire_module.ClaimedRunExecutor(deps).fire(
                        claimed_task,
                        lease,
                    )
                )
            await poll_grid(
                "manual run did not fail fast",
                lambda: (
                    checked_clock.is_set()
                    or any(row.status == "failed" for row in store.list_runs(task.id)[0])
                ),
                timeout_s=budget(5),
            )
            assert not checked_clock.is_set(), "Manual Run now entered the reconnect grace"
            rows, _ = store.list_runs(task.id)
            assert len(rows) == 1 and rows[0].error_code == "host_offline"
            assert rows[0].status == "failed" and rows[0].conversation_id is None
            return
        if scenario in {"host_reads", "host_reads_reconnect"}:
            from tests._helpers.statements import recorded_statements

            statements = capture.enter_context(recorded_statements(db_uri))
        if scenario == "host_reads":
            resolved = await fire_module._resolve_effective_task(deps, task)
            assert resolved.host_id == host_id
            host_reads = [query for query in statements if "from hosts" in query.lower()]
            assert len(host_reads) == 1, "Availability must reuse selection's keyed read"
            assert "hosts.host_id =" in host_reads[0]
            statements.clear()
            peer = asyncio.create_task(host_peer())
            await timers.fire_latest()
            await poll_grid(
                "host_reads: online fire did not launch",
                lambda: bool(launch_frames),
                timeout_s=budget(10),
            )
            host_reads = [query for query in statements if "from hosts" in query.lower()]
            assert host_reads and len(host_reads) <= 6, host_reads
            assert all("hosts.host_id =" in query for query in host_reads), host_reads
            assert not checked_clock.is_set(), "An online host entered the reconnect grace"
            return
        if scenario == "accounting_during_wait":
            store.configure_dispatch(True)
            assert store.initialize_next_run_at(task, int(due))
            task = store.get(task.id)
            run = store.claim_scheduled_run(
                task,
                now=int(clock.now()),
                next_run_at=int(due) + 3600,
                host_id=host_id,
                lease_seconds=300,
            )
            lease = StartupLease(store, run, now=clock.now, lease_seconds=300)
            scheduled_fire = asyncio.create_task(
                fire_module.ClaimedRunExecutor(deps, now=clock.now).fire(task, lease)
            )
        else:
            await timers.fire_latest()
        await poll_grid(
            "scheduled fire did not reach the reconnect grace or a run row",
            lambda: (
                checked_clock.is_set()
                or any(row.status != "starting" for row in store.list_runs(task.id)[0])
            ),
            timeout_s=budget(5),
        )
        assert checked_clock.is_set(), "The fire failed before its reconnect grace"
        expected_statuses = ["starting"] if scenario == "accounting_during_wait" else []
        assert [row.status for row in store.list_runs(task.id)[0]] == expected_statuses
        clock.advance(1 if scenario == "accounting_during_wait" else 179)
        assert [row.status for row in store.list_runs(task.id)[0]] == expected_statuses
        if scenario == "accounting_during_wait":
            # A separate manual run's accounting must not invalidate a waiting occurrence.
            monkeypatch.setattr(
                "omnigent.stores.scheduled_task_store.sqlalchemy_store.now_epoch",
                lambda: int(clock.now()),
            )
            manual = store.request_manual_run(
                store.get(task.id),
                now=int(clock.now()),
                trigger_key=manual_trigger_key(),
                host_id=host_id,
            )
            manual_task, manual = store.claim_pending_run(
                manual,
                now=int(clock.now()),
                lease_seconds=120,
            )
            await fire_module.ClaimedRunExecutor(deps, now=clock.now).fire(
                manual_task, StartupLease(store, manual, now=clock.now, lease_seconds=120)
            )
            assert store.get_run(manual.id).error_code == "host_offline"
            assert store.get(task.id).updated_at > task.updated_at
        changed_during_wait = scenario in {
            "gone",
            "paused",
            "changed_prompt",
            "changed_schedule",
            "changed_host",
        }
        if changed_during_wait:
            # Same-second edits must invalidate the saved launch snapshot too.
            if scenario == "gone":
                store.delete(task.id)
            else:
                changes = {
                    "paused": {"state": "paused"},
                    "changed_prompt": {"prompt": "Use the new instructions"},
                    "changed_schedule": {"rrule": "FREQ=DAILY"},
                    "changed_host": {"host_id": uuid.uuid4().hex},
                }[scenario]
                updated = store.update(task.id, **changes)
                assert updated.updated_at == task.updated_at
        if (
            scenario
            in {
                "reconnect",
                "host_reads_reconnect",
                "accounting_during_wait",
                "refused_then_reconnect",
            }
            or changed_during_wait
        ):
            hosts.upsert_on_connect(host_id, "scheduled-host", "local")
            conn = registry.register(host_id, FakeWebSocket(), _make_hello(), owner="local")
            peer = asyncio.create_task(host_peer())
            if changed_during_wait:
                await poll_grid(
                    "edited task: no launch or skip row",
                    lambda: bool(launch_frames) or bool(store.list_runs(task.id)[0]),
                    timeout_s=budget(10),
                )
                assert not launch_frames, "A task edited during reconnect still launched"
                rows, _ = store.list_runs(task.id)
                assert len(rows) == 1 and rows[0].status == "skipped"
                assert rows[0].error_code in {"task_unavailable", "task_changed"}
                return
            await poll_grid(
                "reconnect: host reconnected but no launch frame",
                lambda: (
                    bool(launch_frames) or (scheduled_fire is not None and scheduled_fire.done())
                ),
                timeout_s=budget(10),
            )
            assert launch_frames, store.list_runs(task.id)[0]
            session = deps.conversation_store.get_conversation(launch_frames[0]["session_id"])
            assert session is not None and session.host_id == host_id
            assert session.workspace == "/repo"
            if scenario == "host_reads_reconnect":
                host_reads = [query for query in statements if "from hosts" in query.lower()]
                assert host_reads and len(host_reads) <= 6, host_reads
                assert all("hosts.host_id =" in query for query in host_reads), host_reads
        else:
            clock.advance(1)
            await poll_grid(
                "offline fire: no run row",
                lambda: bool(store.list_runs(task.id)[0]),
                timeout_s=budget(5),
            )
            rows, _ = store.list_runs(task.id)
            assert len(rows) == 1
            assert rows[0].status == "failed" and rows[0].error_code == "host_offline"
            assert rows[0].scheduled_at == due and rows[0].fired_at >= due + 180
            assert not launch_frames
    finally:
        capture.close()
        engine.stop()
        registry.deregister(host_id)
        if refused_host_id is not None:
            registry.deregister(refused_host_id)
        if scheduled_fire is not None:
            scheduled_fire.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduled_fire
        if manual_fire is not None:
            manual_fire.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await manual_fire
        for pending in list(fire_module._PENDING_FIRES):
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pending
        if peer is not None:
            peer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await peer
