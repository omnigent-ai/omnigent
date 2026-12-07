"""Automations due at the same moment start spread over the fire-stagger window."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest

from omnigent.entities.scheduled_task import ScheduledTask
from omnigent.server.scheduled import dispatch_scheduler
from omnigent.server.scheduled.dispatch_scheduler import (
    PersistentTaskScheduler,
    ScheduledTaskDispatchHooks,
)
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
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    tasks = _hourly_tasks(store, 12)
    due = tasks[0].next_run_at
    assert {task.next_run_at for task in tasks} == {due}

    claimed_at = await _claim_times(store, due, fire_stagger=lambda: _WINDOW_S, seconds=_WINDOW_S)

    # Each occurrence is claimed at the first poll at or past its own offset.
    assert claimed_at == {task.id: due + fire_offset_seconds(task.id, _WINDOW_S) for task in tasks}
    assert len(set(claimed_at.values())) > 1
    for task in tasks:
        [run] = store.list_runs(task.id)[0]
        # Only the moment of claiming moved: the occurrence keeps its time and key.
        assert (run.scheduled_at, run.trigger_key) == (due, f"schedule:{due}")
        assert store.get(task.id).next_run_at == due + 3600


def _raises() -> float:
    raise RuntimeError("unreadable")


@pytest.mark.parametrize(
    "fire_stagger",
    [None, lambda: 0, lambda: -1, lambda: float("nan"), _raises],
    ids=["no-hook", "zero", "negative", "nan", "raises"],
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
