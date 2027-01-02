"""Automations due at the same moment start spread over the fire-stagger window."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from collections.abc import Callable, Collection, Sequence
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from omnigent.entities.scheduled_task import ScheduledTask
from omnigent.server.scheduled import dispatch_scheduler
from omnigent.server.scheduled.dispatch_scheduler import (
    TRIGGER_POLL_SECONDS,
    PersistentTaskScheduler,
    ScheduledTaskDispatchHooks,
)
from omnigent.server.scheduled.fire import build_busy_until
from omnigent.server.scheduled.schedule import fire_offset_seconds, is_trigger_automation
from omnigent.stores.scheduled_task_store import sqlalchemy_store
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.scheduled.test_scheduler import FakeClock

_CREATED_AT = 1_800_000_000
_WINDOW_S = 120
_TRIGGER_PROMPT = "This automation watches Jira and starts one Omnigent session per new item."


@pytest.fixture
def store(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> SqlAlchemyScheduledTaskStore:
    # Every task is created at the same instant, so all share one hourly occurrence.
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: _CREATED_AT)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    return store


def _hourly_tasks(store: SqlAlchemyScheduledTaskStore, count: int) -> list[ScheduledTask]:
    tasks = []
    for index in range(count):
        seed = f"task-{index}"
        task_id = uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex
        store.create(task_id, seed, "prompt", "FREQ=HOURLY", None, uuid.uuid4().hex, "UTC")
        tasks.append(store.get(task_id))
    return tasks


async def _claim_times(
    store: SqlAlchemyScheduledTaskStore,
    start: int,
    *,
    fire_stagger: Callable[[], float] | None,
    seconds: int,
) -> dict[str, int]:
    """Poll once a second for *seconds* from *start*; return when each task's run was claimed."""
    clock = FakeClock(start)
    claimed_at: dict[str, int] = {}

    async def fire(snapshot, lease) -> None:
        claimed_at[snapshot.id] = int(clock.now())
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), now=clock.now, fire_stagger=fire_stagger
    )
    for _ in range(seconds):
        await scheduler.poll_once()
        if scheduler._recovery is not None:
            await scheduler._recovery
        await asyncio.gather(*list(scheduler._startups.values()))
        clock.advance(1)
    return claimed_at


def test_offset_is_stable_and_inside_the_window() -> None:
    ids = [uuid.uuid4().hex for _ in range(200)]
    offsets = [fire_offset_seconds(task_id, _WINDOW_S) for task_id in ids]

    assert offsets == [fire_offset_seconds(task_id, _WINDOW_S) for task_id in ids]
    assert all(0 <= offset < _WINDOW_S for offset in offsets)
    # 200 IDs do not all hash to a few seconds of the window.
    assert len(set(offsets)) > _WINDOW_S // 4
    # The offset comes from the ID alone, so every replica computes the same one.
    assert fire_offset_seconds("0123456789abcdef0123456789abcdef", _WINDOW_S) == 22
    assert fire_offset_seconds(ids[0], 0) == 0
    assert fire_offset_seconds(ids[0], -5) == 0


async def test_tasks_due_together_are_claimed_across_the_window(
    store: SqlAlchemyScheduledTaskStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    tasks = _hourly_tasks(store, 12)
    due = tasks[0].next_run_at
    assert {task.next_run_at for task in tasks} == {due}

    claimed_at = await _claim_times(store, due, fire_stagger=lambda: _WINDOW_S, seconds=_WINDOW_S)

    # Each occurrence is claimed at the first poll at or past its own offset.
    offsets = {task.id: fire_offset_seconds(task.id, _WINDOW_S) for task in tasks}
    assert claimed_at == {task.id: due + offsets[task.id] for task in tasks}
    assert len(set(claimed_at.values())) > 1
    # The claim event records the planned wait, so a delay metric can leave it out.
    claimed = [
        record.attributes
        for record in caplog.records
        if getattr(record, "event_name", None) == "scheduled_run_claimed"
    ]
    assert {
        event["task_id"]: (event["claim_delay_seconds"], event["stagger_offset_seconds"])
        for event in claimed
    } == {task_id: (offset, offset) for task_id, offset in offsets.items()}
    for task in tasks:
        [run] = store.list_runs(task.id)[0]
        # Only the moment of claiming moved: the occurrence keeps its time and key.
        assert (run.scheduled_at, run.trigger_key) == (due, f"schedule:{due}")
        assert store.get(task.id).next_run_at == due + 3600


def _raises() -> float:
    raise RuntimeError("unreadable")


@pytest.mark.parametrize(
    "fire_stagger",
    [None, lambda: 0, lambda: float("nan"), _raises],
    ids=["no-hook", "zero", "nan", "raises"],
)
async def test_without_a_usable_window_every_task_is_claimed_at_the_first_poll(
    store: SqlAlchemyScheduledTaskStore, fire_stagger: Callable[[], float] | None
) -> None:
    tasks = _hourly_tasks(store, 5)
    due = tasks[0].next_run_at

    claimed_at = await _claim_times(store, due, fire_stagger=fire_stagger, seconds=1)

    assert claimed_at == {task.id: due for task in tasks}


async def test_an_occurrence_already_late_past_the_window_is_claimed_at_once(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    tasks = _hourly_tasks(store, 5)
    late = tasks[0].next_run_at + _WINDOW_S

    claimed_at = await _claim_times(store, late, fire_stagger=lambda: _WINDOW_S, seconds=1)

    assert claimed_at == {task.id: late for task in tasks}


def test_the_window_is_half_the_gap_to_the_next_occurrence_at_most(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    [task] = _hourly_tasks(store, 1)
    due = task.next_run_at
    ready_at = PersistentTaskScheduler._stagger_ready_at

    # With the next occurrence 60 seconds away the window is 30, not 120.
    assert ready_at(
        task, next_run=due + 60, stagger_seconds=_WINDOW_S
    ) == due + fire_offset_seconds(task.id, 30)
    # Occurrences a second apart leave no room to stagger.
    assert ready_at(task, next_run=due + 1, stagger_seconds=_WINDOW_S) == due
    # A schedule's last occurrence has no next one, so it uses the whole window.
    assert ready_at(task, next_run=None, stagger_seconds=_WINDOW_S) == due + fire_offset_seconds(
        task.id, _WINDOW_S
    )
    assert ready_at(task, next_run=None, stagger_seconds=0) == due


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "timer"},
        {"kind": "reminder"},
        # A trigger automation: it continues one session with a trigger template's prompt.
        {"session_mode": "continue", "prompt": "trigger"},
    ],
    ids=["timer", "reminder", "trigger"],
)
def test_only_a_scheduled_automation_is_staggered(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch, changes: dict[str, str]
) -> None:
    monkeypatch.setattr(
        dispatch_scheduler,
        "is_trigger_automation",
        lambda task: task.session_mode == "continue" and task.prompt == "trigger",
    )
    [task] = _hourly_tasks(store, 1)
    assert fire_offset_seconds(task.id, _WINDOW_S) > 0
    ready_at = PersistentTaskScheduler._stagger_ready_at

    exempt = dataclasses.replace(task, **changes)

    assert ready_at(task, next_run=None, stagger_seconds=_WINDOW_S) > task.next_run_at
    assert ready_at(exempt, next_run=None, stagger_seconds=_WINDOW_S) == exempt.next_run_at


async def test_a_deferred_occurrence_is_not_searched_again_until_it_is_claimable(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    [task] = _hourly_tasks(store, 1)
    due = task.next_run_at
    offset = fire_offset_seconds(task.id, _WINDOW_S)
    assert offset > 1
    searches: list[int] = []
    search = dispatch_scheduler.next_scheduled_time

    def counted(candidate: ScheduledTask, now: int) -> int | None:
        searches.append(now)
        return search(candidate, now)

    monkeypatch.setattr(dispatch_scheduler, "next_scheduled_time", counted)

    claimed_at = await _claim_times(store, due, fire_stagger=lambda: _WINDOW_S, seconds=offset + 1)

    assert claimed_at == {task.id: due + offset}
    # One search when the occurrence is first deferred and one when it is claimed,
    # however many polls came between.
    assert searches == [due, due + offset]


async def _poll(scheduler: PersistentTaskScheduler) -> None:
    await scheduler.poll_once()
    if scheduler._recovery is not None:
        await scheduler._recovery
    await asyncio.gather(*list(scheduler._startups.values()))


async def test_a_deferred_automation_edited_into_a_trigger_is_claimed_at_the_next_poll(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    # No busy hook, as with a deployment's own executor, so the edit below does
    # not move next_run_at and the deferral remembered for it still matches.
    task_id = uuid.uuid5(uuid.NAMESPACE_DNS, "task-0").hex
    store.create(
        task_id,
        "task-0",
        "prompt",
        "FREQ=HOURLY",
        None,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
    )
    task = store.get(task_id)
    due = task.next_run_at
    assert fire_offset_seconds(task.id, _WINDOW_S) > 1
    clock = FakeClock(due)
    claimed_at: dict[str, int] = {}

    async def fire(snapshot, lease) -> None:
        claimed_at[snapshot.id] = int(clock.now())
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), now=clock.now, fire_stagger=lambda: _WINDOW_S
    )
    await _poll(scheduler)
    assert claimed_at == {}

    edited = store.update(task.id, prompt=_TRIGGER_PROMPT)
    assert edited is not None
    assert is_trigger_automation(edited)
    assert edited.next_run_at == due
    clock.advance(1)
    await _poll(scheduler)

    # A trigger automation is never staggered, so the old deadline no longer holds it.
    assert claimed_at == {task.id: due + 1}


async def test_turning_the_window_off_claims_a_deferred_occurrence_at_the_next_poll(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    [task] = _hourly_tasks(store, 1)
    due = task.next_run_at
    assert fire_offset_seconds(task.id, _WINDOW_S) > 1
    clock = FakeClock(due)
    window = float(_WINDOW_S)
    claimed_at: dict[str, int] = {}

    async def fire(snapshot, lease) -> None:
        claimed_at[snapshot.id] = int(clock.now())
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), now=clock.now, fire_stagger=lambda: window
    )
    await _poll(scheduler)
    assert claimed_at == {}

    window = 0
    clock.advance(1)
    await _poll(scheduler)

    assert claimed_at == {task.id: due + 1}


def test_the_hooks_carry_the_window_to_the_scheduler() -> None:
    assert ScheduledTaskDispatchHooks().fire_stagger is None

    def window() -> float:
        return _WINDOW_S

    assert ScheduledTaskDispatchHooks(fire_stagger=window).fire_stagger is window


def test_positional_hooks_keep_their_event_group_setting() -> None:
    """The trigger poll policy follows the existing fields, so positional callers keep theirs."""

    async def owns(keys: Sequence[str]) -> Collection[str]:
        return keys

    def enabled() -> bool:
        return True

    hooks = ScheduledTaskDispatchHooks(None, None, owns, None, enabled, None, None, True)

    assert hooks.delivers_event_groups is True
    assert hooks.trigger_poll_policy is None


class _Clock:
    def __init__(self, start: float) -> None:
        self.t = start

    def now(self) -> float:
        return self.t


def _trigger_task(store, **kwargs):
    return store.create(
        uuid.uuid4().hex,
        "Trigger",
        _TRIGGER_PROMPT,
        kwargs.pop("rrule", "FREQ=HOURLY"),
        None,
        uuid.uuid4().hex,
        "UTC",
        session_mode="continue",
        **kwargs,
    )


def test_trigger_creation_resume_edits_and_recurring_polls_use_live_delay(
    store, monkeypatch
) -> None:
    delay = 300
    clock = _Clock(_CREATED_AT)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock.t))
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(),
        busy_until=AsyncMock(return_value=None),
        trigger_poll_policy=lambda: lambda task: delay + fire_offset_seconds(task.id, 61),
        now=clock.now,
    )
    asyncio.run(_poll(scheduler))
    task = _trigger_task(store)
    offset = fire_offset_seconds(task.id, 61)
    assert task.next_run_at == _CREATED_AT + 300 + offset
    assert (
        asyncio.run(scheduler._next_occurrence(task, _CREATED_AT + 1000))
        == _CREATED_AT + 1300 + offset
    )
    store.update(task.id, state="paused")
    clock.t += 10
    delay = 480
    resumed = store.update(task.id, state="active")
    assert resumed.next_run_at == int(clock.t) + 480 + offset
    ordinary = store.create(
        uuid.uuid4().hex, "Ordinary", "prompt", "FREQ=HOURLY", None, uuid.uuid4().hex, "UTC"
    )
    edited = store.update(ordinary.id, prompt=_TRIGGER_PROMPT, session_mode="continue")
    assert edited.next_run_at == int(clock.t) + 480 + fire_offset_seconds(ordinary.id, 61)
    delay = 120
    assert (
        asyncio.run(scheduler._next_occurrence(resumed, int(clock.t)))
        == int(clock.t) + 120 + offset
    )


@pytest.mark.parametrize("delay", [120, 300, 600])
def test_standard_trigger_template_uses_configured_interval(store, delay) -> None:
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(),
        busy_until=AsyncMock(return_value=None),
        trigger_poll_policy=lambda: lambda task: delay,
    )
    asyncio.run(_poll(scheduler))
    # The web trigger form saves a ten-minute rule; the server picks earlier polls.
    task = _trigger_task(store, rrule="FREQ=MINUTELY;INTERVAL=10")
    assert task.next_run_at == _CREATED_AT + delay
    for elapsed in range(delay, 1800, delay):
        expected = _CREATED_AT + elapsed + delay
        assert asyncio.run(scheduler._next_occurrence(task, _CREATED_AT + elapsed)) == expected


def test_trigger_polls_respect_schedule_end_and_shorter_user_schedule(store) -> None:
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(),
        busy_until=AsyncMock(return_value=None),
        trigger_poll_policy=lambda: lambda task: 360,
    )
    asyncio.run(_poll(scheduler))
    task = _trigger_task(store, rrule="FREQ=MINUTELY;INTERVAL=5;COUNT=2")
    assert task.next_run_at == _CREATED_AT + 300
    assert asyncio.run(scheduler._next_occurrence(task, _CREATED_AT + 300)) == _CREATED_AT + 600
    assert asyncio.run(scheduler._next_occurrence(task, _CREATED_AT + 600)) is None


def test_trigger_delay_does_not_delay_ordinary_tasks_or_manual_runs(store) -> None:
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(),
        busy_until=AsyncMock(return_value=None),
        trigger_poll_policy=lambda: lambda task: 360,
    )
    asyncio.run(_poll(scheduler))
    [ordinary] = _hourly_tasks(store, 1)
    assert ordinary.next_run_at == _CREATED_AT + 3600
    trigger = _trigger_task(store)
    run = store.request_manual_run(
        trigger, now=_CREATED_AT, trigger_key="manual:test", host_id=None
    )
    assert run.scheduled_at == _CREATED_AT
    assert store.get(trigger.id).next_run_at == _CREATED_AT + 360


def test_busy_trigger_uses_live_delay_but_keeps_quiet_period_and_backstop(store) -> None:
    task = _trigger_task(store, session_id=uuid.uuid4().hex)
    task = dataclasses.replace(task, last_run_at=_CREATED_AT)
    activity = SimpleNamespace(
        live_status="running",
        runner_id="runner",
        pending_elicitation_count=0,
        updated_at=_CREATED_AT,
    )
    # Session activity is the external dependency; runs use the real store.
    conversation_store = SimpleNamespace(
        get_session_activity=lambda ids: {task.session_id: activity}
    )
    check = build_busy_until(
        SimpleNamespace(
            app_state=None, conversation_store=conversation_store, scheduled_task_store=store
        )
    )
    assert asyncio.run(check(task, _CREATED_AT + 120, 360)) == _CREATED_AT + 480
    assert asyncio.run(check(task, _CREATED_AT + 480, 360)) == _CREATED_AT + 600
    assert asyncio.run(check(task, _CREATED_AT + 600, 360)) is None
    activity.live_status = "idle"
    activity.updated_at = _CREATED_AT + 100
    assert asyncio.run(check(task, _CREATED_AT + 120, 360)) == _CREATED_AT + 220
    assert asyncio.run(check(task, _CREATED_AT + 220, 360)) is None


@pytest.mark.parametrize("with_policy", [False, True], ids=["default", "policy"])
async def test_the_busy_check_is_given_the_trigger_poll_delay(
    store: SqlAlchemyScheduledTaskStore, with_policy: bool
) -> None:
    clock = FakeClock(_CREATED_AT)
    # A busy session's poll moves on by the delay the scheduler passes.
    busy = AsyncMock(side_effect=lambda task, now, recheck_s: now + recheck_s)
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(),
        now=clock.now,
        busy_until=busy,
        trigger_poll_policy=(lambda: lambda task: 300 + fire_offset_seconds(task.id, 61))
        if with_policy
        else None,
    )
    await _poll(scheduler)
    task = _trigger_task(store)
    delay = 300 + fire_offset_seconds(task.id, 61) if with_policy else TRIGGER_POLL_SECONDS
    assert task.next_run_at == _CREATED_AT + delay

    clock.advance(delay)
    await _poll(scheduler)

    assert busy.await_args is not None
    assert busy.await_args.args[1:] == (task.next_run_at, delay)
    assert store.list_runs(task.id)[0] == []
    assert store.get(task.id).next_run_at == task.next_run_at + delay


def test_trigger_due_claims_persist_the_jittered_next_check(store) -> None:
    clock = _Clock(_CREATED_AT)
    claimed = []

    async def fire(task, lease):
        claimed.append(task.id)
        await lease.finish("succeeded")

    async def run():
        scheduler = PersistentTaskScheduler(
            store,
            fire,
            AsyncMock(),
            busy_until=AsyncMock(return_value=None),
            trigger_poll_policy=lambda: lambda task: 300 + fire_offset_seconds(task.id, 61),
            now=clock.now,
        )
        await _poll(scheduler)
        tasks = [_trigger_task(store) for _ in range(12)]
        assert len({task.next_run_at for task in tasks}) > 1
        for elapsed in [299, 330, 360]:
            clock.t = _CREATED_AT + elapsed
            await scheduler.poll_once()
            if scheduler._recovery is not None:
                await scheduler._recovery
            await asyncio.gather(*list(scheduler._startups.values()))
            assert set(claimed) == {task.id for task in tasks if task.next_run_at <= clock.t}
        for task in tasks:
            [run] = store.list_runs(task.id)[0]
            assert run.scheduled_at == task.next_run_at
            assert store.get(task.id).next_run_at == run.fired_at + 300 + fire_offset_seconds(
                task.id, 61
            )
        await scheduler.stop()

    asyncio.run(run())


def test_policy_snapshot_updates_each_scan_and_rolls_back(store) -> None:
    clock = _Clock(_CREATED_AT)
    delay = [120]
    fired = []

    def policy():
        value = delay[0]
        return lambda task: value

    async def fire(task, lease):
        fired.append(task.id)
        await lease.finish("succeeded")

    async def run():
        scheduler = PersistentTaskScheduler(
            store,
            fire,
            AsyncMock(),
            busy_until=AsyncMock(return_value=None),
            trigger_poll_policy=policy,
            now=clock.now,
        )
        task = _trigger_task(store)
        assert task.next_run_at == _CREATED_AT + 120
        delay[0] = 300
        clock.t += 120
        await scheduler.poll_once()
        await asyncio.gather(*list(scheduler._startups.values()))
        assert fired == [task.id]
        assert store.get(task.id).next_run_at == int(clock.t) + 300
        delay[0] = 120
        clock.t += 300
        await scheduler.poll_once()
        await asyncio.gather(*list(scheduler._startups.values()))
        assert fired == [task.id, task.id]
        assert store.get(task.id).next_run_at == int(clock.t) + 120
        if scheduler._recovery is not None:
            await scheduler._recovery
        await scheduler.stop()

    asyncio.run(run())


def _unreadable_policy() -> Callable[[ScheduledTask], int]:
    raise RuntimeError("policy unavailable")


@pytest.mark.parametrize(
    "trigger_poll_policy",
    [None, _unreadable_policy, lambda: TRIGGER_POLL_SECONDS * 3],
    ids=["no-hook", "raises", "not-callable"],
)
async def test_without_a_usable_policy_every_trigger_uses_the_default_delay(
    store: SqlAlchemyScheduledTaskStore, trigger_poll_policy
) -> None:
    # OSS default: an unset, failing or unusable policy keeps the two-minute poll.
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(),
        busy_until=AsyncMock(return_value=None),
        trigger_poll_policy=trigger_poll_policy,
    )
    await _poll(scheduler)

    task = _trigger_task(store)

    assert task.next_run_at == _CREATED_AT + TRIGGER_POLL_SECONDS
    later = _CREATED_AT + 1000
    assert await scheduler._next_occurrence(task, later) == later + TRIGGER_POLL_SECONDS
    assert scheduler.trigger_poll_seconds(task) == TRIGGER_POLL_SECONDS


def _unreadable_delay(task: ScheduledTask) -> int:
    raise RuntimeError("delay unavailable")


@pytest.mark.parametrize(
    "delay",
    [lambda task: 0, lambda task: -60, lambda task: 0.5, lambda task: True, _unreadable_delay],
    ids=["zero", "negative", "fractional", "bool", "raises"],
)
async def test_an_unusable_trigger_delay_falls_back_to_the_default(
    store: SqlAlchemyScheduledTaskStore, delay
) -> None:
    # A delay of zero or less would save each next check as already due, and the
    # claim would never run it.
    clock = FakeClock(_CREATED_AT)
    fired: list[str] = []

    async def fire(snapshot, lease) -> None:
        fired.append(snapshot.id)
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(
        store,
        fire,
        AsyncMock(),
        now=clock.now,
        busy_until=AsyncMock(return_value=None),
        trigger_poll_policy=lambda: delay,
    )
    await _poll(scheduler)
    task = _trigger_task(store)
    assert task.next_run_at == _CREATED_AT + TRIGGER_POLL_SECONDS

    clock.advance(TRIGGER_POLL_SECONDS)
    await _poll(scheduler)

    assert fired == [task.id]
    [run] = store.list_runs(task.id)[0]
    assert (run.scheduled_at, run.status) == (task.next_run_at, "running")
    assert store.get(task.id).next_run_at == run.fired_at + TRIGGER_POLL_SECONDS
    await scheduler.stop()
