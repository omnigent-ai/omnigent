"""Database scheduler contracts against the real store, without hosts or sandboxes."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.server.scheduled.dispatch_scheduler import (
    TRIGGER_POLL_SECONDS,
    PersistentTaskScheduler,
    ScheduledTaskDispatchHooks,
    StartupLease,
    StartupLeaseLost,
)
from omnigent.server.scheduled.schedule import (
    fire_offset_seconds,
    next_scheduled_time,
    occurrence_host_id,
    sandbox_host_id,
    scheduled_trigger_key,
    timer_rule,
)
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server.scheduled.test_scheduler import FakeClock

_SCHEDULER_LOGGER = "omnigent.server.scheduled.dispatch_scheduler"


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    return store


def _task(
    store: SqlAlchemyScheduledTaskStore,
    seed: str = "task",
    rrule: str = "FREQ=HOURLY",
    prompt: str = "prompt",
    **kwargs,
):
    task = store.create(
        uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex,
        seed,
        prompt,
        rrule,
        None,
        uuid.uuid4().hex,
        "UTC",
        **kwargs,
    )
    return store.get(task.id)


def _create_tasks_half_past_the_hour(monkeypatch) -> None:
    """Pin task creation to half past an hour.

    ``store.create`` schedules from the wall clock, so a test clock a minute past
    ``created_at`` reaches the next hourly occurrence whenever the test runs in the
    last minute of an hour, and that occurrence fires beside the run under test.
    """
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: 1_800_000_000 + 30 * 60)


def _events(caplog, event_name: str) -> list[dict]:
    return [
        {**record.attributes, "session_id": getattr(record, "session_id", None)}
        for record in caplog.records
        if getattr(record, "event_name", None) == event_name
    ]


async def _drain(scheduler: PersistentTaskScheduler) -> None:
    if scheduler._recovery is not None:
        await scheduler._recovery
    await asyncio.gather(*list(scheduler._startups.values()))


async def test_a_rule_is_validated_until_it_passes_then_not_again(store, monkeypatch) -> None:
    """Each validation is a thread hop that enumerates the rule; a passed rule needs neither."""
    from omnigent.server.scheduled import dispatch_scheduler
    from omnigent.server.scheduled.rrule import RRuleSearchError

    task = _task(store)
    original = dispatch_scheduler.validate_rrule
    validated: list[str] = []

    def validate(rule, **kwargs):
        validated.append(rule)
        if len(validated) == 1:
            raise RRuleSearchError("RRULE validation exceeds the supported time limit")
        return original(rule, **kwargs)

    monkeypatch.setattr(dispatch_scheduler, "validate_rrule", validate)
    scheduler = PersistentTaskScheduler(store, AsyncMock(), AsyncMock(return_value=None))
    try:
        with pytest.raises(RRuleSearchError):
            await scheduler._validate_schedule(task)
        assert await scheduler._validate_schedule(task)
        assert await scheduler._validate_schedule(task)
        assert validated == [task.rrule, task.rrule]
    finally:
        await scheduler.stop()


async def test_enabling_dispatch_does_not_replay_legacy_timer_occurrences(store, monkeypatch):
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    store.configure_dispatch(False)
    task = _task(store)
    assert task.next_run_at is None
    clock = FakeClock(task.created_at + 30 * 86400)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock.now()))
    store.update(task.id, rrule="FREQ=DAILY;BYHOUR=9")
    store.update(task.id, last_run_at=int(clock.now()))
    assert store.get(task.id).next_run_at is None
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert store.get(task.id).next_run_at > clock.now()
    assert _task(store, "created_after_enabling").next_run_at is not None


async def test_bootstrap_retries_after_concurrent_metadata_edit(store, monkeypatch):
    store.configure_dispatch(False)
    task = _task(store)
    original = store.initialize_next_run_at
    attempts = 0

    def initialize(snapshot, next_run_at):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            store.update(task.id, prompt="edited during bootstrap")
        return original(snapshot, next_run_at)

    monkeypatch.setattr(store, "initialize_next_run_at", initialize)
    scheduler = PersistentTaskScheduler(store, AsyncMock(), AsyncMock())
    await scheduler.poll_once()
    await _drain(scheduler)
    assert store.get(task.id).next_run_at is None
    await scheduler.poll_once()
    await _drain(scheduler)
    assert store.get(task.id).next_run_at is not None
    assert store.get(task.id).prompt == "edited during bootstrap"
    assert attempts == 2


async def test_unfinished_fire_return_warns_and_leaves_run_for_recovery(store, caplog):
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    recover = AsyncMock(return_value="failed")
    scheduler = PersistentTaskScheduler(store, AsyncMock(), recover, now=clock.now)
    await scheduler.poll_once()
    await _drain(scheduler)
    run = store.list_runs(task.id)[0][0]
    assert run.status == "starting"
    assert "no final startup outcome was recorded" in caplog.text
    clock.advance(120)
    await scheduler.poll_once()
    await _drain(scheduler)
    recover.assert_awaited_once_with(run)
    assert store.list_runs(task.id)[0][0].status == "failed"


# COUNT=1 is a reminder whose minute passed during an outage: it still runs once,
# completes, and is never replayed.
@pytest.mark.parametrize("rrule", ["FREQ=HOURLY", "FREQ=HOURLY;COUNT=1"])
async def test_two_pollers_fire_once_and_do_not_catch_up_outage(store, rrule) -> None:
    with workspace_scope(42):
        task = _task(store, rrule=rrule)
    clock = FakeClock(task.next_run_at + 7200)
    fired = []

    async def fire(snapshot, lease):
        assert current_workspace_id() == 42
        assert snapshot == task
        fired.append(lease.run)
        session_id = uuid.uuid4().hex
        await lease.attach_session(session_id)
        assert store.list_runs(task.id)[0][0].conversation_id == session_id
        assert lease.run.status == "starting"
        await lease.finish("running")

    schedulers = [
        PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now) for _ in range(2)
    ]
    await asyncio.gather(*(scheduler.poll_once() for scheduler in schedulers))
    await asyncio.gather(*(_drain(scheduler) for scheduler in schedulers))
    assert len(fired) == 1
    assert fired[0].scheduled_at == task.next_run_at
    with workspace_scope(42):
        saved = store.get(task.id)
        if rrule.endswith("COUNT=1"):
            assert (saved.state, saved.next_run_at) == ("completed", None)
        else:
            assert saved.next_run_at > clock.now()
        assert len(store.list_runs(task.id)[0]) == 1
    await schedulers[0].poll_once()
    await _drain(schedulers[0])
    assert len(fired) == 1
    if rrule.endswith("COUNT=1"):
        # Even an hour later, when the rule would match again, nothing replays.
        clock.advance(3600)
        await schedulers[0].poll_once()
        await _drain(schedulers[0])
        assert len(fired) == 1


async def test_a_pending_reminder_survives_a_restart_and_fires_once(db_uri, store) -> None:
    from datetime import UTC, datetime, timedelta

    from omnigent.tools.builtins.scheduled_tasks import reminder_rrule

    when = (datetime.now(UTC) + timedelta(hours=2)).replace(second=0, microsecond=0)
    task = _task(
        store,
        rrule=reminder_rrule(when),
        session_mode="continue",
        session_id=uuid.uuid4().hex,
        kind="reminder",
    )
    assert task.next_run_at == int(when.timestamp())
    fired = []

    async def fire(snapshot, lease):
        fired.append(lease.run)
        await lease.attach_session(snapshot.session_id)
        await lease.finish("running")

    def restarted(clock: FakeClock) -> PersistentTaskScheduler:
        # A new process: a fresh store and scheduler over the same database.
        fresh = SqlAlchemyScheduledTaskStore(db_uri)
        fresh.configure_dispatch(True)
        return PersistentTaskScheduler(fresh, fire, AsyncMock(), now=clock.now)

    clock = FakeClock(task.next_run_at - 60)
    scheduler = restarted(clock)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert fired == []

    clock.advance(120)
    scheduler = restarted(clock)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert [run.scheduled_at for run in fired] == [task.next_run_at]
    saved = store.get(task.id)
    assert (saved.state, saved.next_run_at, saved.kind) == ("completed", None, "reminder")

    # Another restart a year later, when the rule's date comes round again, replays nothing.
    clock.advance(366 * 86400)
    scheduler = restarted(clock)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert len(fired) == 1
    assert len(store.list_runs(task.id)[0]) == 1


async def test_scan_pages_past_unowned_tasks_and_ownership_errors(
    store, caplog, monkeypatch
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    caplog.set_level(logging.INFO)
    clock = FakeClock()
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock.now()))
    tasks = []
    for seed in range(3):
        tasks.append(_task(store, str(seed), host_id=uuid.uuid4().hex))
        clock.advance(1)
    clock = FakeClock(max(task.next_run_at for task in tasks))
    ordered = store.list_due_tasks(int(clock.now()))
    own = ordered[-1]
    calls = []

    async def owned(keys):
        calls.append(list(keys))
        if keys == [ordered[0].host_id]:
            raise RuntimeError("no assignment")
        return [key for key in keys if key == own.host_id]

    async def fire(task, lease):
        assert lease.run.host_id == own.host_id
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), owned_hosts=owned, now=clock.now, batch_size=1
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    # One lookup per page; a failed lookup skips only its own page.
    assert calls == [[task.host_id] for task in ordered]
    failures = _events(caplog, "scheduled_task_operation_failed")
    assert [event["operation"] for event in failures] == ["claim"]
    assert store.list_runs(own.id)[0][0].status == "running"
    assert store.list_runs(ordered[0].id)[0] == []
    observed = _events(caplog, "scheduled_run_occurrence_observed")
    assert [event["task_id"] for event in observed] == [own.id]
    assert all(event["observed_at"] == int(clock.now()) for event in observed)
    assert all(event["rrule"] == tasks[0].rrule for event in observed)
    created_at_by_task_id = {task.id: task.created_at for task in tasks}
    assert all(
        event["schedule_anchor"] == created_at_by_task_id[event["task_id"]] for event in observed
    )

    await scheduler.poll_once()
    await _drain(scheduler)
    assert len(_events(caplog, "scheduled_run_occurrence_observed")) == len(observed)
    clock.advance(3600)
    await scheduler.poll_once()
    await _drain(scheduler)
    later = _events(caplog, "scheduled_run_occurrence_observed")[len(observed) :]
    assert len(later) == 1
    assert later[0]["task_id"] == own.id
    assert later[0]["scheduled_at"] != next(
        e["scheduled_at"] for e in observed if e["task_id"] == own.id
    )


async def test_replicas_observe_only_owned_staggered_occurrences(store, caplog, monkeypatch):
    _create_tasks_half_past_the_hour(monkeypatch)
    tasks = [_task(store, str(i), host_id=uuid.uuid4().hex) for i in range(2)]
    due = tasks[0].next_run_at
    assert {task.next_run_at for task in tasks} == {due}
    assert all(fire_offset_seconds(task.id, 120) > 0 for task in tasks)
    clock = FakeClock(due)
    caplog.set_level(logging.INFO)

    async def fire(task, lease):
        await lease.finish("running")

    schedulers = [
        PersistentTaskScheduler(
            store,
            fire,
            AsyncMock(),
            owned_hosts=AsyncMock(side_effect=lambda keys, host=task.host_id: [host]),
            fire_stagger=lambda: 120,
            now=clock.now,
        )
        for task in tasks
    ]
    for index, scheduler in enumerate(schedulers):
        await scheduler.poll_once()
        observed = _events(caplog, "scheduled_run_occurrence_observed")
        assert [event["task_id"] for event in observed] == [task.id for task in tasks[: index + 1]]
        assert all(event["observed_at"] == due for event in observed)
    assert all(store.list_runs(task.id)[0] == [] for task in tasks)

    for scheduler in schedulers:
        await scheduler.poll_once()
    assert len(_events(caplog, "scheduled_run_occurrence_observed")) == 2
    clock.advance(120)
    for scheduler in schedulers:
        await scheduler.poll_once()
        await _drain(scheduler)
    assert len(_events(caplog, "scheduled_run_occurrence_observed")) == 2
    assert all(len(store.list_runs(task.id)[0]) == 1 for task in tasks)


async def test_startup_limit_leaves_unclaimed_work_for_next_poll(store, caplog) -> None:
    caplog.set_level(logging.INFO)
    tasks = [_task(store, str(i)) for i in range(2)]
    clock = FakeClock(max(task.next_run_at for task in tasks))
    started = asyncio.Event()
    release = asyncio.Event()

    async def fire(task, lease):
        started.set()
        await release.wait()
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now, max_startups=1)
    await scheduler.poll_once()
    await asyncio.wait_for(started.wait(), 10)
    [waiting] = store.list_due_tasks(int(clock.now()))
    observed = _events(caplog, "scheduled_run_occurrence_observed")
    assert {event["task_id"] for event in observed} == {task.id for task in tasks}
    assert any(
        event["task_id"] == waiting.id and event["observed_at"] == int(clock.now())
        for event in observed
    )
    clock.advance(15)
    await scheduler.poll_once()
    assert _events(caplog, "scheduled_run_occurrence_observed") == observed
    release.set()
    await _drain(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert store.list_due_tasks(int(clock.now())) == []
    assert _events(caplog, "scheduled_run_occurrence_observed") == observed


@pytest.mark.parametrize("transient_failure", [False, True])
async def test_heartbeat_renews_only_local_startup_and_stops_after_prompt(
    store, monkeypatch, transient_failure
) -> None:
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    started = asyncio.Event()
    renewed = asyncio.Event()
    release = asyncio.Event()
    leases = []
    original_renew = store.renew_starting_run
    loop = asyncio.get_running_loop()

    failed_once = False
    renewing = asyncio.Event()
    clock_advanced = threading.Event()

    def renew(run_id, *, now, lease_seconds):
        def renewal_time():
            nonlocal failed_once
            timestamp = now()
            if transient_failure and not failed_once and timestamp == task.next_run_at + 30:
                failed_once = True
                raise RuntimeError("temporary database outage")
            return timestamp

        # Advance the clock while a heartbeat is already in flight.
        if started.is_set() and not clock_advanced.is_set():
            loop.call_soon_threadsafe(renewing.set)
            assert clock_advanced.wait(10)
        result = original_renew(run_id, now=renewal_time, lease_seconds=lease_seconds)
        if (
            result is not None
            and result.lease_expires_at == task.next_run_at + 150
            and (failed_once or not transient_failure)
        ):
            loop.call_soon_threadsafe(renewed.set)
        return result

    monkeypatch.setattr(store, "renew_starting_run", renew)

    async def fire(task, lease):
        leases.append(lease)
        started.set()
        await release.wait()
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), now=clock.now, renewal_seconds=0.01
    )
    try:
        await scheduler.poll_once()
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.wait_for(renewing.wait(), 10)
        clock.advance(30)
        clock_advanced.set()
        await asyncio.wait_for(renewed.wait(), 10)
        assert store.list_runs(task.id)[0][0].lease_expires_at == task.next_run_at + 150
        release.set()
        await _drain(scheduler)
        assert leases[0].run.status == "running"
        assert failed_once is transient_failure
        assert store.list_runs(task.id)[0][0].lease_expires_at is None
        clock.advance(200)
        await scheduler.poll_once()
        assert store.list_runs(task.id)[0][0].status == "running"
    finally:
        clock_advanced.set()
        await scheduler.stop()


async def test_cancelled_renewal_finishes_before_the_next_lease_update(store, monkeypatch):
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    clock.advance(30)
    committed = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = store.renew_starting_run

    def slow_reply(*args, **kwargs):
        updated = original(*args, **kwargs)
        loop.call_soon_threadsafe(committed.set)
        assert release.wait(10)
        return updated

    monkeypatch.setattr(store, "renew_starting_run", slow_reply)
    renewal = asyncio.create_task(lease.check())
    try:
        await asyncio.wait_for(committed.wait(), 10)
        renewal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(renewal, 10)
        # The database committed, but the cancelled caller has not received its result.
        assert store.list_runs(task.id)[0][0].lease_expires_at > lease.run.lease_expires_at
        finishing = asyncio.create_task(lease.finish("running"))
        release.set()
        await asyncio.wait_for(finishing, 10)
        assert lease.run == store.list_runs(task.id)[0][0]
        assert lease.run.status == "running"
    finally:
        release.set()
        await asyncio.gather(renewal, return_exceptions=True)


@pytest.mark.parametrize("cancel_when", ["never", "while_writing", "after_write"])
@pytest.mark.parametrize("failure", [RuntimeError, StartupLeaseLost])
async def test_lease_write_failure_after_cancellation_is_logged_once(
    store, monkeypatch, caplog, cancel_when, failure
):
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    error = failure("lease write failed")

    def failing_write(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        raise error

    monkeypatch.setattr(store, "renew_starting_run", failing_write)
    caller = asyncio.create_task(lease.check())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        writes = list(lease._writes)
        if cancel_when == "while_writing":
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
        elif cancel_when == "after_write":
            # Done callbacks run before the shielded caller resumes.
            assert len(writes) == 1
            writes[0].add_done_callback(lambda _: caller.cancel())
        release.set()
        if cancel_when == "never":
            with pytest.raises(failure):
                await asyncio.wait_for(caller, 10)
        elif cancel_when == "after_write":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(caller, 10)
            assert writes[0].done()
        await asyncio.wait_for(asyncio.gather(*writes, return_exceptions=True), 10)
        records = [r for r in caplog.records if r.name.endswith("dispatch_scheduler")]
        if cancel_when != "never" and failure is RuntimeError:
            assert len(records) == 1
            assert records[0].levelno == logging.ERROR
            assert run.id in records[0].message
            assert records[0].exc_info[1] is error
        else:
            assert records == []
        assert store.list_runs(task.id)[0] == [run]
    finally:
        release.set()
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        await asyncio.wait_for(asyncio.gather(*list(lease._writes), return_exceptions=True), 10)


@pytest.mark.parametrize("operation", ["renew", "attach", "finish"])
async def test_cancelled_lease_write_waiting_for_lock_never_reaches_store(
    store, monkeypatch, operation
):
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    committed = asyncio.Event()
    queued = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = store.renew_starting_run
    calls = []

    def slow_reply(*args, **kwargs):
        calls.append("renew")
        updated = original(*args, **kwargs)
        loop.call_soon_threadsafe(committed.set)
        assert release.wait(10)
        return updated

    async def waiting_write():
        queued.set()
        if operation == "renew":
            await lease.check()
        elif operation == "attach":
            await lease.attach_session("cancelled-session")
        else:
            await lease.finish("running")

    monkeypatch.setattr(store, "renew_starting_run", slow_reply)
    renewal = asyncio.create_task(lease.check())
    waiter = None
    try:
        await asyncio.wait_for(committed.wait(), 10)
        expected = store.list_runs(task.id)[0][0]
        waiter = asyncio.create_task(waiting_write())
        await asyncio.wait_for(queued.wait(), 10)
        waiter.cancel()
        renewal.cancel()
        for caller in (waiter, renewal):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(caller, 10)
        clock.advance(100)
        release.set()
        await asyncio.wait_for(asyncio.gather(*list(lease._writes)), 10)
        assert calls == ["renew"]
        assert lease.run == store.list_runs(task.id)[0][0] == expected
        # Completion of the cancelled in-flight write must also release the lock.
        await asyncio.wait_for(lease.finish("running"), 10)
        assert lease.run.status == "running"
    finally:
        release.set()
        for caller in (renewal, waiter):
            if caller is not None:
                caller.cancel()
                await asyncio.gather(caller, return_exceptions=True)
        await asyncio.wait_for(asyncio.gather(*list(lease._writes), return_exceptions=True), 10)


@pytest.mark.parametrize(
    "interruption",
    [
        "lease_loss",
        "renewal_timeout",
        "stop",
        "stop_during_finish",
        "executor_error",
        "running_executor_error",
    ],
)
async def test_interrupted_executor_stops_and_preserves_run_state(
    store, monkeypatch, caplog, interruption
):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    entered = asyncio.Event()
    exited = asyncio.Event()
    renewal_blocked = asyncio.Event()
    finish_blocked = asyncio.Event()
    release = threading.Event()
    leases = []
    loop = asyncio.get_running_loop()
    original_renew = store.renew_starting_run
    original_transition = store.transition_starting_run

    def hanging_renewal(*args, **kwargs):
        loop.call_soon_threadsafe(renewal_blocked.set)
        assert release.wait(10)
        return original_renew(*args, **kwargs)

    def blocked_transition(*args, **kwargs):
        loop.call_soon_threadsafe(finish_blocked.set)
        assert release.wait(10)
        return original_transition(*args, **kwargs)

    if interruption == "stop_during_finish":
        monkeypatch.setattr(store, "transition_starting_run", blocked_transition)

    async def fire(task, lease):
        leases.append(lease)
        entered.set()
        try:
            if interruption in {"running_executor_error", "stop_during_finish"}:
                await lease.finish("running")
            if interruption in {"executor_error", "running_executor_error"}:
                raise RuntimeError("executor could not complete startup")
            await asyncio.Event().wait()
        finally:
            exited.set()

    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(return_value=None), now=clock.now, renewal_seconds=0.01
    )
    if interruption == "renewal_timeout":
        heartbeat_ready = asyncio.Event()
        original_heartbeat = scheduler._heartbeat

        async def heartbeat(lease):
            await heartbeat_ready.wait()
            await original_heartbeat(lease)

        monkeypatch.setattr(scheduler, "_heartbeat", heartbeat)
    try:
        await scheduler.poll_once()
        startups = list(scheduler._startups.values())
        await asyncio.wait_for(entered.wait(), 10)
        if interruption == "lease_loss":
            monkeypatch.setattr(store, "renew_starting_run", lambda *args, **kwargs: None)
        elif interruption == "renewal_timeout":
            monkeypatch.setattr(store, "renew_starting_run", hanging_renewal)
            clock.advance(119)
            # Capture the heartbeat's real timeout after advancing the fake clock.
            heartbeat_ready.set()
            await asyncio.wait_for(renewal_blocked.wait(), 10)
            clock.advance(1)
        elif interruption == "stop":
            await asyncio.wait_for(scheduler.stop(), 10)
        elif interruption == "stop_during_finish":
            await asyncio.wait_for(finish_blocked.wait(), 10)
            await asyncio.wait_for(scheduler.stop(), 10)
            # The shielded write commits after its caller was cancelled.
            release.set()
            await asyncio.wait_for(
                asyncio.gather(*list(leases[0]._writes), return_exceptions=True), 10
            )
        await asyncio.wait_for(asyncio.gather(*startups, return_exceptions=True), 10)
        assert exited.is_set()
        assert all(startup.cancelled() or startup.exception() is None for startup in startups)
        # gather can return without yielding when startups are already done, so yield once
        # to run the scheduler's done callback that forgets each finished startup.
        await asyncio.sleep(0)
        assert scheduler._startups == {}
        run = store.list_runs(task.id)[0][0]
        expected_status = (
            "running"
            if interruption in {"running_executor_error", "stop_during_finish"}
            else "starting"
        )
        assert run.status == expected_status
        assert (run.lease_expires_at is None) == (expected_status == "running")
        records = [
            record
            for record in caplog.records
            if record.name.endswith("dispatch_scheduler") and record.levelno >= logging.WARNING
        ]
        if interruption in {"lease_loss", "renewal_timeout"}:
            assert len(records) == 1
            assert records[0].levelno == logging.WARNING
            assert records[0].exc_info is None
            assert "Startup lease lost" in records[0].message
        if interruption == "renewal_timeout":
            # The executor stops while the database thread is still blocked.
            assert not release.is_set()
            assert leases[0]._writes
            release.set()
            await asyncio.wait_for(
                asyncio.gather(*list(leases[0]._writes), return_exceptions=True), 10
            )
            assert store.list_runs(task.id)[0][0] == run
        if interruption in {"executor_error", "running_executor_error"}:
            assert f"status={expected_status}" in records[0].message
            assert "recovery" not in records[0].message
            assert "executor could not complete startup" in caplog.text
            assert records[0].levelno == logging.ERROR
            assert records[0].exc_info is not None
        expected_outcome = {
            "lease_loss": "lease_lost",
            "renewal_timeout": "lease_lost",
            "stop": "cancelled",
            "stop_during_finish": "running",
            "executor_error": "interrupted",
            "running_executor_error": "running",
        }[interruption]
        # A startup that ends with a write in flight is logged once that write settles.
        await poll_until_async(lambda: _events(caplog, "scheduled_run_startup_ended"))
        assert [event["outcome"] for event in _events(caplog, "scheduled_run_startup_ended")] == [
            expected_outcome
        ]
    finally:
        release.set()
        await scheduler.stop()
        for lease in leases:
            await asyncio.wait_for(
                asyncio.gather(*list(lease._writes), return_exceptions=True), 10
            )


@pytest.mark.parametrize("blocked_at", ["ownership", "claim"])
async def test_stop_prevents_a_poll_from_starting_more_work(store, monkeypatch, blocked_at):
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = store.claim_scheduled_run

    def block():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)

    def claim(*args, **kwargs):
        run = original(*args, **kwargs)
        block()
        return run

    async def owned(keys):
        if blocked_at == "ownership":
            await asyncio.to_thread(block)
        return keys

    if blocked_at == "claim":
        monkeypatch.setattr(store, "claim_scheduled_run", claim)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(return_value=None), now=clock.now, owned_hosts=owned
    )
    poll = asyncio.create_task(scheduler.poll_once())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(scheduler.stop(), 10)
        release.set()
        await asyncio.wait_for(poll, 10)
        await _drain(scheduler)
        fire.assert_not_awaited()
        runs = store.list_runs(task.id)[0]
        assert len(runs) == (1 if blocked_at == "claim" else 0)
        assert all(run.status == "starting" for run in runs)
        clock.advance(3600)
        await scheduler.poll_once()
        assert store.list_runs(task.id)[0] == runs
    finally:
        release.set()
        await asyncio.gather(poll, return_exceptions=True)
        await scheduler.stop()


async def test_expiry_cancels_old_executor_and_reconciles_without_refiring(store, caplog) -> None:
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    fire_calls = 0

    async def fire(task, lease):
        nonlocal fire_calls
        fire_calls += 1
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    reconciled = []

    async def recover(run):
        # This fake executor has not sent a prompt or created a sandbox.
        assert cancelled.is_set()
        reconciled.append(run)
        return "failed"

    scheduler = PersistentTaskScheduler(store, fire, recover, now=clock.now)
    try:
        await scheduler.poll_once()
        await asyncio.wait_for(started.wait(), 10)
        # Let the first poll's sweep finish, so the next poll starts a fresh one.
        assert scheduler._recovery is not None
        await scheduler._recovery
        clock.advance(120)
        await scheduler.poll_once()
        await _drain(scheduler)
        assert cancelled.is_set()
        assert reconciled[0].status == "starting"
        assert store.list_runs(task.id)[0][0].status == "failed"
        assert fire_calls == 1
        assert [e["outcome"] for e in _events(caplog, "scheduled_run_startup_ended")] == [
            "cancelled"
        ]
        assert [e["outcome"] for e in _events(caplog, "scheduled_run_recovered")] == ["failed"]
    finally:
        await scheduler.stop()


@pytest.mark.parametrize("outcome", ["running", "failed"])
async def test_new_owner_does_not_renew_other_process_claim(store, outcome) -> None:
    task = _task(store, execution_target="managed_sandbox")
    clock = FakeClock(task.next_run_at)
    host = occurrence_host_id(task, f"schedule:{task.next_run_at}")
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=host,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    session_id = uuid.uuid4().hex
    await lease.attach_session(session_id)
    run = lease.run
    recovered = AsyncMock(return_value=outcome)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(store, fire, recovered, now=clock.now)
    clock.advance(30)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert store.list_runs(task.id)[0][0].lease_expires_at == run.lease_expires_at
    recovered.assert_not_awaited()
    clock.advance(90)
    await scheduler.poll_once()
    await _drain(scheduler)
    recovered.assert_awaited_once_with(run)
    fire.assert_not_awaited()
    recovered_run = store.list_runs(task.id)[0][0]
    assert recovered_run.status == outcome
    assert recovered_run.conversation_id == session_id
    assert recovered_run.lease_expires_at is None
    assert (recovered_run.finished_at is None) == (outcome == "running")


async def test_recovery_skips_unowned_hosts_and_ownership_errors(store) -> None:
    with workspace_scope(42):
        tasks = [_task(store, str(i), host_id=uuid.uuid4().hex) for i in range(3)]
        clock = FakeClock(max(task.next_run_at for task in tasks))
        for task in tasks:
            store.claim_scheduled_run(
                task,
                now=int(clock.now()),
                next_run_at=int(clock.now()) + 3600,
                host_id=task.host_id,
                lease_seconds=120,
            )
    clock.advance(120)
    runs = store.list_expired_starting_runs(int(clock.now()))
    checked = []
    failing = {runs[0].host_id}
    owned_keys = {runs[-1].host_id}

    async def owned(keys):
        checked.extend(keys)
        if set(keys) & failing:
            raise RuntimeError("ownership lookup unavailable")
        return [key for key in keys if key in owned_keys]

    async def recover(run):
        assert current_workspace_id() == 42
        return "running"

    recovery = AsyncMock(side_effect=recover)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, recovery, owned_hosts=owned, now=clock.now, batch_size=1
    )
    try:
        for index in range(len(runs)):
            await scheduler.poll_once()
            await _drain(scheduler)
            assert checked == [run.host_id for run in runs[: index + 1]]
        recovery.assert_awaited_once_with(runs[-1])
        fire.assert_not_awaited()
        assert store.list_expired_starting_runs(int(clock.now())) == runs[:2]
        with workspace_scope(42):
            assert store.list_runs(runs[-1].scheduled_task_id)[0][0].status == "running"

        # A failed lookup's page is checked again only after the scan wraps.
        failing.clear()
        owned_keys.add(runs[0].host_id)
        for _ in range(2):
            await scheduler.poll_once()
            await _drain(scheduler)
        assert checked == [run.host_id for run in runs] + [runs[0].host_id]
        assert recovery.await_args_list[-1].args == (runs[0],)
        assert store.list_expired_starting_runs(int(clock.now())) == [runs[1]]
    finally:
        await scheduler.stop()


async def test_late_recovery_result_cannot_overwrite_another_replica(store, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    clock.advance(120)
    second_entered = asyncio.Event()
    first_committed = asyncio.Event()
    loop = asyncio.get_running_loop()
    original_transition = store.transition_starting_run
    results = []

    def transition(snapshot, **kwargs):
        result = original_transition(snapshot, **kwargs)
        results.append(result)
        if result is not None:
            loop.call_soon_threadsafe(first_committed.set)
        return result

    monkeypatch.setattr(store, "transition_starting_run", transition)

    async def preserve(snapshot):
        assert snapshot == run
        await asyncio.wait_for(second_entered.wait(), 10)
        return "running"

    async def stale_failure(snapshot):
        assert snapshot == run
        second_entered.set()
        await asyncio.wait_for(first_committed.wait(), 10)
        return "failed"

    fire = AsyncMock()
    schedulers = [
        PersistentTaskScheduler(store, fire, recovery, now=clock.now)
        for recovery in (preserve, stale_failure)
    ]
    try:
        await asyncio.gather(*(scheduler.poll_once() for scheduler in schedulers))
        await asyncio.wait_for(
            asyncio.gather(*(_drain(scheduler) for scheduler in schedulers)), 10
        )
        assert len(results) == 2
        assert results[0].status == "running"
        assert results[1] is None
        recorded = store.list_runs(task.id)[0][0]
        assert recorded == results[0]
        assert recorded.error is None
        fire.assert_not_awaited()
        # Each replica logs when its own write finishes, in either order.
        outcomes = [event["outcome"] for event in _events(caplog, "scheduled_run_recovered")]
        assert sorted(outcomes) == ["running", "superseded"]
    finally:
        await asyncio.gather(*(scheduler.stop() for scheduler in schedulers))


async def test_lease_checkpoint_cannot_revive_expired_claim(store) -> None:
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    clock.advance(120)
    with pytest.raises(StartupLeaseLost):
        await lease.check()
    with pytest.raises(StartupLeaseLost):
        await lease.finish("running")
    assert store.list_runs(task.id)[0][0] == run


async def test_loop_retries_after_boot_database_outage_and_stops(store, monkeypatch) -> None:
    original = store.list_uninitialized_tasks
    attempts = 0
    recovered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def read(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary outage")
        result = original(**kwargs)
        loop.call_soon_threadsafe(recovered.set)
        return result

    monkeypatch.setattr(store, "list_uninitialized_tasks", read)
    scheduler = PersistentTaskScheduler(store, AsyncMock(), AsyncMock(), poll_seconds=0.01)
    await scheduler.start()
    await scheduler.start()
    try:
        await asyncio.wait_for(recovered.wait(), 10)
        assert attempts == 2
        assert scheduler.is_started
    finally:
        await scheduler.stop()
    assert not scheduler.is_started
    recovered.clear()
    await scheduler.start()
    try:
        await asyncio.wait_for(recovered.wait(), 10)
        assert scheduler.is_started
    finally:
        await scheduler.stop()


@pytest.mark.parametrize("failure", ["exception", "timeout", "unknown", "skipped", "invalid"])
@pytest.mark.parametrize("deleted", [False, True])
async def test_expired_cleanup_failure_is_retried_without_another_fire(
    store, failure, deleted, caplog
) -> None:
    task = _task(store, execution_target="managed_sandbox")
    healthy_task = _task(store, "healthy-expired", execution_target="managed_sandbox")
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=occurrence_host_id(task, f"schedule:{task.next_run_at}"),
        lease_seconds=120,
    )
    # One second later, so the failing run is first in the scan order.
    healthy_run = store.claim_scheduled_run(
        healthy_task,
        now=int(clock.now()) + 1,
        next_run_at=healthy_task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    if deleted:
        assert store.delete(task.id)
    clock.advance(121)

    async def recovery(recovered):
        if recovered.id == healthy_run.id:
            return "failed"
        assert store.get(task.id) is not None
        assert recovered.host_id == occurrence_host_id(task, f"schedule:{task.next_run_at}")
        if recover.await_count == 1:
            if failure == "unknown":
                return None
            if failure in {"skipped", "invalid"}:
                return failure
            if failure == "timeout":
                await asyncio.Event().wait()
            raise RuntimeError("cleanup unavailable")
        return "failed"

    recover = AsyncMock(side_effect=recovery)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, recover, now=clock.now, recovery_seconds=0.05, batch_size=1
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    assert store.list_runs(task.id)[0] == [run]
    if failure in {"skipped", "invalid"}:
        assert "Invalid recovery result" in caplog.text
    elif failure == "timeout":
        assert "Recovery timed out" in caplog.text
    # The next page is the healthy run; the failed run waits for the scan to wrap.
    await scheduler.poll_once()
    await _drain(scheduler)
    assert recover.await_args.args == (healthy_run,)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert recover.await_count == 2
    await scheduler.poll_once()
    await _drain(scheduler)
    if deleted:
        await poll_until_async(
            lambda: store.get(task.id) is None and store.list_runs(task.id)[0] == []
        )
    else:
        # The last sweep can time out while its transition still commits in a thread.
        await poll_until_async(lambda: store.list_runs(task.id)[0][0].status == "failed")
    assert recover.await_count == 3
    assert recover.await_args.args == (run,)
    fire.assert_not_awaited()


async def test_recovery_retries_discovery_and_resumes_deleted_task_purge(
    store, monkeypatch, caplog
):
    monkeypatch.setattr(store, "_deleted_task_purge_batch_size", 1)
    deleted = [_task(store, f"deleted-{index}") for index in range(2)]
    for task in deleted:
        for index in range(2):
            store.create_run(uuid.uuid4().hex, task.id, "succeeded", index)
        # Simulate interruption after the deletion marker commits.
        store.update(task.id, state="deleted")
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    clock.advance(120)
    # Expires after the first scan's cutoff, so it must wait for the scan to wrap.
    late_task = _task(store, "expires-after-cutoff")
    late_run = store.claim_scheduled_run(
        late_task,
        now=int(clock.now()),
        next_run_at=late_task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    original_list = store.list_expired_starting_runs
    original_purge = store.purge_deleted_tasks
    discovery_calls = 0
    purge_cursors = []

    def discover(*args, **kwargs):
        nonlocal discovery_calls
        discovery_calls += 1
        if discovery_calls == 1:
            raise RuntimeError("recovery discovery unavailable")
        return original_list(*args, **kwargs)

    def purge(*, after=None, limit=100):
        purge_cursors.append(after)
        if len(purge_cursors) == 2:
            raise RuntimeError("purge temporarily unavailable")
        return original_purge(after=after, limit=limit)

    monkeypatch.setattr(store, "list_expired_starting_runs", discover)
    monkeypatch.setattr(store, "purge_deleted_tasks", purge)
    fire = AsyncMock()
    recover = AsyncMock(return_value="failed")
    scheduler = PersistentTaskScheduler(store, fire, recover, now=clock.now, batch_size=1)
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        assert sum(len(store.list_runs(item.id)[0]) for item in deleted) == 3
        recover.assert_not_awaited()
        cursor = scheduler._cleanup_cursor
        assert cursor is not None and cursor[2] is not None
        scan_cutoff = scheduler._recovery_cutoff
        assert scan_cutoff == int(clock.now())
        # The discovery failure leaves the cutoff in place while time passes.
        clock.advance(120)
        await scheduler.poll_once()
        await _drain(scheduler)
        assert scheduler._cleanup_cursor == cursor
        recover.assert_awaited_once_with(run)
        assert scheduler._recovery_cutoff == scan_cutoff
        # The empty page after the first run wraps the scan, so late_run waits.
        await scheduler.poll_once()
        await _drain(scheduler)
        recover.assert_awaited_once_with(run)
        assert scheduler._recovery_cutoff is None
        await scheduler.poll_once()
        await _drain(scheduler)
        assert recover.await_count == 2
        assert recover.await_args.args == (late_run,)
        for _ in range(10):
            await scheduler.poll_once()
            await _drain(scheduler)
            if scheduler._cleanup_cursor is None:
                break
        else:
            pytest.fail("Deleted-task cleanup did not finish")
        assert purge_cursors[:3] == [None, cursor, cursor]
        assert all(store.get(item.id) is None for item in deleted)
        assert store.list_runs(task.id)[0][0].status == "failed"
        fire.assert_not_awaited()
        failed = _events(caplog, "scheduled_task_operation_failed")
        assert [event["operation"] for event in failed] == ["recovery", "cleanup"]
    finally:
        await scheduler.stop()


async def test_recovery_timeout_allows_inflight_transition_to_finish(store, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    clock.advance(120)
    entered = asyncio.Event()
    release = threading.Event()
    committed = asyncio.Event()
    loop = asyncio.get_running_loop()
    original = store.transition_starting_run

    def delayed_transition(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        result = original(*args, **kwargs)
        loop.call_soon_threadsafe(committed.set)
        return result

    monkeypatch.setattr(store, "transition_starting_run", delayed_transition)
    fire = AsyncMock()
    recover = AsyncMock(return_value="running")
    scheduler = PersistentTaskScheduler(
        store,
        fire,
        recover,
        now=clock.now,
        recovery_seconds=0.1,
    )
    try:
        await scheduler.poll_once()
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(_drain(scheduler), 10)
        assert "Recovery timed out" in caplog.text
        assert "an in-flight database update may still complete" in caplog.text
        assert store.list_runs(task.id)[0][0].status == "starting"
        release.set()
        await asyncio.wait_for(committed.wait(), 10)
        assert store.list_runs(task.id)[0][0].status == "running"
        # The late commit is still logged, after the timeout.
        await poll_until_async(lambda: len(_events(caplog, "scheduled_run_recovered")) == 2)
        assert [event["outcome"] for event in _events(caplog, "scheduled_run_recovered")] == [
            "timeout",
            "running",
        ]
        await scheduler.poll_once()
        await _drain(scheduler)
        recover.assert_awaited_once()
        fire.assert_not_awaited()
    finally:
        release.set()
        await scheduler.stop()


def test_d1_dispatch_is_rejected_before_polling(store, monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        store, "_engine", SimpleNamespace(dialect=SimpleNamespace(name="cloudflare_d1"))
    )
    with pytest.raises(NotImplementedError, match="multi-statement transactions"):
        PersistentTaskScheduler(store, AsyncMock(), AsyncMock())


@pytest.mark.parametrize("bootstrap", [False, True])
async def test_subminimum_legacy_schedule_is_paused(store, bootstrap, caplog) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    task = _task(store)
    invalid = store.update(task.id, rrule="FREQ=MINUTELY")
    clock = FakeClock(invalid.next_run_at)
    if bootstrap:
        with store._session_immediate("test_legacy_schedule") as session:
            session.execute(
                update(SqlScheduledTask)
                .where(SqlScheduledTask.id == task.id)
                .values(next_run_at=None)
            )
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(return_value=None), now=clock.now)
    await scheduler.poll_once()
    await _drain(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    assert store.get(task.id).state == "paused"
    assert store.get(task.id).next_run_at is None
    assert caplog.text.count("invalid schedule") == 1


@pytest.mark.parametrize("action", ["check", "attach_session", "finish"])
async def test_lease_expiring_while_waiting_for_row_lock_is_not_revived(
    store, monkeypatch, action
) -> None:
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlScheduledTaskRun

    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=int(clock.now()),
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    clock.advance(119)
    original_get = Session.get

    def delayed_get(session, entity, *args, **kwargs):
        row = original_get(session, entity, *args, **kwargs)
        if entity is SqlScheduledTaskRun and kwargs.get("with_for_update"):
            clock.advance(2)
        return row

    monkeypatch.setattr(Session, "get", delayed_get)
    with pytest.raises(StartupLeaseLost):
        if action == "check":
            await lease.check()
        elif action == "attach_session":
            await lease.attach_session(uuid.uuid4().hex)
        else:
            await lease.finish("running")
    assert store.list_runs(task.id)[0] == [run]


async def test_slow_recovery_does_not_block_due_tasks_and_is_drained_on_stop(store) -> None:
    expired_task = _task(store, "expired")
    due_task = _task(store, "due")
    clock = FakeClock(max(expired_task.next_run_at, due_task.next_run_at))
    expired_run = store.claim_scheduled_run(
        expired_task,
        now=int(clock.now()),
        next_run_at=int(clock.now()) + 3600,
        host_id=None,
        lease_seconds=120,
    )
    clock.advance(120)
    recovering = asyncio.Event()
    cancelled = asyncio.Event()

    async def recover(run):
        recovering.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def fire(task, lease):
        assert task.id == due_task.id
        await lease.finish("running")

    recovery = AsyncMock(side_effect=recover)
    scheduler = PersistentTaskScheduler(
        store,
        fire,
        recovery,
        now=clock.now,
        recovery_seconds=60,
    )
    try:
        await scheduler.poll_once()
        await asyncio.wait_for(recovering.wait(), 10)
        await asyncio.gather(*list(scheduler._startups.values()))
        assert store.list_runs(due_task.id)[0][0].status == "running"
        await scheduler.poll_once()
        recovery.assert_awaited_once_with(expired_run)
        assert not cancelled.is_set()
    finally:
        await scheduler.stop()
    assert cancelled.is_set()
    assert store.list_runs(expired_task.id)[0] == [expired_run]


@pytest.mark.parametrize("bootstrap", [False, True])
@pytest.mark.parametrize("failure", ["validation", "calculation", "unexpected"])
async def test_schedule_search_failure_preserves_next_run_at_and_retries(
    store, monkeypatch, bootstrap, failure
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask
    from omnigent.server.scheduled import dispatch_scheduler, schedule
    from omnigent.server.scheduled.rrule import RRuleSearchError

    task = _task(store)
    healthy = _task(store, "healthy")
    clock = FakeClock(task.next_run_at)
    if bootstrap:
        with store._session_immediate("test_legacy_schedule") as session:
            session.execute(
                update(SqlScheduledTask)
                .where(SqlScheduledTask.id == task.id)
                .values(next_run_at=None)
            )
    snapshot = store.get(task.id)
    original = schedule.get_next_fire_time
    original_validate = dispatch_scheduler.validate_rrule
    failing = True

    def validate(rule, **kwargs):
        if failing and failure == "validation" and rule == "FREQ=HOURLY":
            raise RRuleSearchError("RRULE validation exceeds the supported time limit")
        return original_validate(rule, **kwargs)

    def calculate(rule, after, tz, *, anchor=None):
        # Distinguish the task without replacing schedule error handling.
        if failing and failure != "validation" and rule == "FREQ=HOURLY":
            if failure == "unexpected":
                raise OverflowError("invalid persisted timestamp")
            raise RRuleSearchError("RRULE search exceeds the supported time limit")
        return original(rule, after, tz, anchor=anchor)

    store.update(healthy.id, rrule="FREQ=HOURLY;INTERVAL=1")
    monkeypatch.setattr(schedule, "get_next_fire_time", calculate)
    monkeypatch.setattr(dispatch_scheduler, "validate_rrule", validate)

    async def fire(task, lease):
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(return_value=None), now=clock.now)
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        assert store.get(task.id) == snapshot
        assert store.list_runs(task.id)[0] == []
        assert store.list_runs(healthy.id)[0][0].status == "running"
        failing = False
        await scheduler.poll_once()
        await _drain(scheduler)
        assert store.get(task.id).next_run_at > clock.now()
        if bootstrap:
            clock.advance(3600)
            await scheduler.poll_once()
            await _drain(scheduler)
        assert store.list_runs(task.id)[0][0].status == "running"
    finally:
        await scheduler.stop()


async def test_initialization_advances_pages_past_bad_rows_while_work_continues(
    store, monkeypatch
):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    legacy = sorted([_task(store, f"legacy-{i}") for i in range(5)], key=lambda task: task.id)
    due = _task(store, "due")
    expired = _task(store, "expired")
    clock = FakeClock(due.next_run_at + 120)
    store.claim_scheduled_run(
        expired,
        now=due.next_run_at,
        next_run_at=due.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    with store._session_immediate("test_uninitialized_tasks") as session:
        session.execute(
            update(SqlScheduledTask)
            .where(SqlScheduledTask.id.in_([t.id for t in legacy]))
            .values(next_run_at=None)
        )
    original = store.initialize_next_run_at
    attempted = []

    def initialize(task, next_run_at):
        attempted.append(task.id)
        if task.id == legacy[0].id:
            raise RuntimeError("bad persisted row")
        return original(task, next_run_at)

    monkeypatch.setattr(store, "initialize_next_run_at", initialize)

    async def fire(task, lease):
        await lease.finish("running")

    recovery = AsyncMock(return_value="failed")
    scheduler = PersistentTaskScheduler(store, fire, recovery, now=clock.now, batch_size=2)
    try:
        for expected in (2, 4, 5):
            await scheduler.poll_once()
            await _drain(scheduler)
            assert len(attempted) == expected
        assert attempted == [task.id for task in legacy]
        assert store.get(legacy[0].id).next_run_at is None
        assert all(store.get(task.id).next_run_at is not None for task in legacy[1:])
        assert store.list_runs(due.id)[0][0].status == "running"
        assert store.list_runs(expired.id)[0][0].status == "failed"
        recovery.assert_awaited_once()
    finally:
        await scheduler.stop()


async def test_heartbeat_stops_retrying_at_last_confirmed_expiry(store, monkeypatch):
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    attempts = 0

    def unavailable(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        clock.advance(60)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "renew_starting_run", unavailable)
    scheduler = PersistentTaskScheduler(
        store, AsyncMock(), AsyncMock(), now=clock.now, renewal_seconds=0.01
    )
    with pytest.raises(StartupLeaseLost, match="expired"):
        await scheduler._heartbeat(lease)
    assert attempts == 2
    assert store.list_runs(task.id)[0] == [run]


async def test_recovery_pages_leave_time_for_cleanup_and_revisit_uncertain_runs(store, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    tasks = [_task(store, f"expired-{index}") for index in range(3)]
    clock = FakeClock(max(task.next_run_at for task in tasks))
    for task in tasks:
        store.claim_scheduled_run(
            task,
            now=int(clock.now()),
            next_run_at=int(clock.now()) + 3600,
            host_id=None,
            lease_seconds=120,
        )
    clock.advance(120)
    runs = store.list_expired_starting_runs(int(clock.now()))
    deleted = _task(store, "deleted")
    store.update(deleted.id, state="deleted")
    recover = AsyncMock(return_value=None)
    scheduler = PersistentTaskScheduler(store, AsyncMock(), recover, now=clock.now, batch_size=1)
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        assert [call.args[0] for call in recover.await_args_list] == runs[:1]
        assert store.get(deleted.id) is None
        # Expires after the scan's cutoff, so it must wait for the next scan.
        later = _task(store, "expires-during-scan")
        later_run = store.claim_scheduled_run(
            later,
            now=int(clock.now()),
            next_run_at=int(clock.now()) + 3600,
            host_id=None,
            lease_seconds=120,
        )
        clock.advance(120)
        for index in range(1, len(runs)):
            await scheduler.poll_once()
            await _drain(scheduler)
            assert [call.args[0] for call in recover.await_args_list] == runs[: index + 1]
            assert store.get(deleted.id) is None
        # New expirations wait for the next scan, so older uncertain work gets a turn.
        # The empty page ends this scan; the following poll revisits uncertain work.
        await scheduler.poll_once()
        await _drain(scheduler)
        assert recover.await_count == len(runs)
        for run in [*runs, later_run]:
            await scheduler.poll_once()
            await _drain(scheduler)
            assert recover.await_args.args == (run,)
        assert recover.await_count == 2 * len(runs) + 1
        # Each inspection that cannot decide logs another uncertain event.
        uncertain = _events(caplog, "scheduled_run_recovered")
        assert len(uncertain) == recover.await_count
        assert {event["outcome"] for event in uncertain} == {"uncertain"}
    finally:
        await scheduler.stop()


async def test_restart_after_stop_starts_recovery_scan_from_the_beginning(store):
    tasks = [_task(store, f"restart-{index}") for index in range(2)]
    clock = FakeClock(max(task.next_run_at for task in tasks))
    for task in tasks:
        store.claim_scheduled_run(
            task,
            now=int(clock.now()),
            next_run_at=int(clock.now()) + 3600,
            host_id=None,
            lease_seconds=120,
        )
    clock.advance(120)
    runs = store.list_expired_starting_runs(int(clock.now()))
    recovered = []
    recovery_started = asyncio.Event()

    async def recover(run):
        recovered.append(run)
        recovery_started.set()
        return

    # The loop polls once on start; the long interval keeps the test to that poll.
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(side_effect=recover),
        now=clock.now,
        batch_size=1,
        poll_seconds=3600,
    )
    try:
        await scheduler.start()
        await asyncio.wait_for(recovery_started.wait(), 10)
        await _drain(scheduler)
        assert recovered == runs[:1]
        await scheduler.stop()
        assert scheduler._recovery_cursor is None
        assert scheduler._recovery_cutoff is None
        clock.advance(10)
        recovery_started.clear()
        await scheduler.start()
        await asyncio.wait_for(recovery_started.wait(), 10)
        await _drain(scheduler)
        # The restarted scan begins at the first run, with a cutoff taken after the restart.
        assert recovered == [runs[0], runs[0]]
        assert scheduler._recovery_cutoff == int(clock.now())
    finally:
        await scheduler.stop()


async def test_debug_events_cover_fire_success_delays_and_recovery(store, caplog):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    pinned = {"execution_target": "connected_host", "host_id": uuid.uuid4().hex}
    tasks = {
        seed: _task(store, seed, **pinned)
        for seed in ("delivered", "failed", "skipped", "unfinished", "interrupted", "duplicate")
    }
    clock = FakeClock(max(task.next_run_at for task in tasks.values()) + 7)
    # Another replica already started this occurrence; a stale cursor revisits it.
    duplicate = tasks["duplicate"]
    started = store.claim_scheduled_run(
        duplicate,
        now=duplicate.next_run_at,
        next_run_at=duplicate.next_run_at + 3600,
        host_id=duplicate.host_id,
        lease_seconds=120,
    )
    store.transition_starting_run(started, now=clock.now, status="running")
    with store._session_immediate("test_revisited_occurrence") as session:
        session.execute(
            update(SqlScheduledTask)
            .where(SqlScheduledTask.id == duplicate.id)
            .values(next_run_at=duplicate.next_run_at)
        )
    session_id = uuid.uuid4().hex
    claims_done = asyncio.Event()

    async def fire(task, lease):
        if task.name == "delivered":
            await lease.attach_session(session_id)
            # Re-recording the same session is not a second session event.
            await lease.attach_session(session_id)
            # Advance only after every claim has read the clock.
            await claims_done.wait()
            clock.advance(3)
            await lease.finish("running")
        elif task.name == "failed":
            await lease.finish("failed", error_code="host_offline")
        elif task.name == "skipped":
            await lease.finish("skipped")
        elif task.name == "interrupted":
            raise RuntimeError("runner start failed")

    recover = AsyncMock(return_value="running")
    scheduler = PersistentTaskScheduler(store, fire, recover, now=clock.now)
    try:
        await scheduler.poll_once()
        claims_done.set()
        await _drain(scheduler)
        clock.advance(120)
        await scheduler.poll_once()
        await _drain(scheduler)
    finally:
        await scheduler.stop()

    names = {task.id: name for name, task in tasks.items()}
    claimed = _events(caplog, "scheduled_run_claimed")
    attempted = _events(caplog, "scheduled_run_claim_attempted")
    assert {event["task_id"] for event in attempted} == {task.id for task in tasks.values()}
    assert all(event["trigger_key"] == f"schedule:{event['scheduled_at']}" for event in attempted)
    assert all(event["trigger_key"] == f"schedule:{event['scheduled_at']}" for event in claimed)
    assert sorted(names[event["task_id"]] for event in claimed) == [
        "delivered",
        "failed",
        "interrupted",
        "skipped",
        "unfinished",
    ]
    assert {(event["target"], event["claim_delay_seconds"]) for event in claimed} == {
        ("connected_host", 7)
    }
    assert [event["task_id"] for event in _events(caplog, "scheduled_run_claim_skipped")] == [
        duplicate.id
    ]
    [attached] = _events(caplog, "scheduled_run_session_attached")
    assert (attached["session_id"], attached["session_delay_seconds"]) == (session_id, 7)
    ended = {
        names[event["task_id"]]: event for event in _events(caplog, "scheduled_run_startup_ended")
    }
    assert {name: event["outcome"] for name, event in ended.items()} == {
        "delivered": "running",
        "failed": "failed",
        "skipped": "skipped",
        "unfinished": "unfinished",
        "interrupted": "interrupted",
    }
    assert ended["delivered"]["prompt_delay_seconds"] == 10
    assert ended["delivered"]["startup_delay_seconds"] == 10
    assert ended["delivered"]["session_id"] == session_id
    assert ended["failed"]["error_code"] == "host_offline"
    # Both unresolved startups are handed to recovery.
    recovered = _events(caplog, "scheduled_run_recovered")
    assert sorted(names[event["task_id"]] for event in recovered) == ["interrupted", "unfinished"]
    assert {event["outcome"] for event in recovered} == {"running"}
    claimed_runs = {event["run_id"] for event in claimed}
    assert {event["run_id"] for event in recovered} <= claimed_runs


@pytest.mark.parametrize(
    "failure",
    [
        "poll",
        "initialize_scan",
        "initialize_task",
        "claim",
        "lease_renewal",
        "recovery_inspection",
    ],
)
async def test_failed_operations_log_debug_events(store, monkeypatch, caplog, failure):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    release = asyncio.Event()

    async def fire(task, lease):
        await release.wait()
        await lease.finish("running")

    def fail(*args, **kwargs):
        raise RuntimeError(f"{failure} unavailable")

    if failure == "poll":
        monkeypatch.setattr(store, "list_due_tasks", fail)
    elif failure == "initialize_scan":
        monkeypatch.setattr(store, "list_uninitialized_tasks", fail)
    elif failure == "initialize_task":
        with store._session_immediate("test_uninitialized_task") as session:
            session.execute(
                update(SqlScheduledTask)
                .where(SqlScheduledTask.id == task.id)
                .values(next_run_at=None)
            )
        monkeypatch.setattr(store, "initialize_next_run_at", fail)
    elif failure == "claim":
        monkeypatch.setattr(store, "claim_scheduled_run", fail)
    elif failure == "lease_renewal":
        original_renew = store.renew_starting_run
        renewals = 0

        def renew_failing_once(*args, **kwargs):
            nonlocal renewals
            renewals += 1
            # The executor's first check succeeds; a heartbeat renewal fails once.
            if renewals == 2:
                raise RuntimeError("renewal unavailable")
            return original_renew(*args, **kwargs)

        monkeypatch.setattr(store, "renew_starting_run", renew_failing_once)
    elif failure == "recovery_inspection":
        store.claim_scheduled_run(
            task,
            now=task.next_run_at,
            next_run_at=task.next_run_at + 3600,
            host_id=None,
            lease_seconds=120,
        )
        clock.advance(120)
    expected = {
        "poll": ("scheduled_task_operation_failed", {"operation": "poll"}),
        "initialize_scan": ("scheduled_task_operation_failed", {"operation": "initialize"}),
        "initialize_task": (
            "scheduled_task_operation_failed",
            {"operation": "initialize", "task_id": task.id},
        ),
        "claim": ("scheduled_task_operation_failed", {"operation": "claim", "task_id": task.id}),
        "lease_renewal": (
            "scheduled_task_operation_failed",
            {"operation": "lease_renewal", "task_id": task.id},
        ),
        "recovery_inspection": (
            "scheduled_run_recovered",
            {"outcome": "error", "task_id": task.id},
        ),
    }
    event_name, attributes = expected[failure]

    def matching():
        return [
            event for event in _events(caplog, event_name) if attributes.items() <= event.items()
        ]

    recover = AsyncMock(side_effect=RuntimeError("inspection failed"))
    scheduler = PersistentTaskScheduler(
        store, fire, recover, now=clock.now, renewal_seconds=0.01, poll_seconds=3600
    )
    try:
        await scheduler.start()
        await poll_until_async(matching)
        if failure == "claim":
            [attempt] = _events(caplog, "scheduled_run_claim_attempted")
            assert attempt["trigger_key"] == matching()[0]["trigger_key"]
            assert matching()[0]["scheduled_at"] == task.next_run_at
            assert matching()[0]["failure_stage"] == "claim"
        if failure == "initialize_scan":
            assert all("task_id" not in event for event in matching())
        if failure == "lease_renewal":
            assert matching()[0]["run_id"] == store.list_runs(task.id)[0][0].id
    finally:
        release.set()
        await scheduler.stop()


async def test_failed_outcome_log_does_not_fail_committed_finish(store, monkeypatch, caplog):
    from omnigent.server.scheduled import dispatch_scheduler

    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    original_info = dispatch_scheduler._logger.info

    def broken_info(message, *args, **kwargs):
        if kwargs.get("extra", {}).get("event_name") == "scheduled_run_startup_ended":
            raise RuntimeError("debug-log sink unavailable")
        return original_info(message, *args, **kwargs)

    monkeypatch.setattr(dispatch_scheduler._logger, "info", broken_info)
    await lease.finish("running")
    assert lease.run.status == store.list_runs(task.id)[0][0].status == "running"
    assert "Could not log a scheduler event" in caplog.text


async def test_recovery_failure_after_timeout_is_still_logged(store, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    clock.advance(120)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def failing_transition(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "transition_starting_run", failing_transition)
    recover = AsyncMock(return_value="running")
    scheduler = PersistentTaskScheduler(
        store, AsyncMock(), recover, now=clock.now, recovery_seconds=0.1
    )
    try:
        await scheduler.poll_once()
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(_drain(scheduler), 10)
        release.set()
        await poll_until_async(lambda: len(_events(caplog, "scheduled_run_recovered")) == 2)
        assert [event["outcome"] for event in _events(caplog, "scheduled_run_recovered")] == [
            "timeout",
            "error",
        ]
        assert "failed after its sweep timed out" in caplog.text
        assert store.list_runs(task.id)[0][0].status == "starting"
    finally:
        release.set()
        await scheduler.stop()


async def test_logged_delays_exclude_database_write_time(store, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at + 4)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    original = store.transition_starting_run

    def slow_transition(*args, **kwargs):
        clock.advance(30)  # A slow database write.
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "transition_starting_run", slow_transition)
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    await lease.attach_session(uuid.uuid4().hex)
    await lease.finish("running")
    [attached] = _events(caplog, "scheduled_run_session_attached")
    [ended] = _events(caplog, "scheduled_run_startup_ended")
    assert attached["session_delay_seconds"] == 4
    assert ended["prompt_delay_seconds"] == 34


async def test_concurrent_session_attachment_logs_one_session(store, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    session_id = uuid.uuid4().hex
    await asyncio.gather(lease.attach_session(session_id), lease.attach_session(session_id))
    assert [
        event["session_id"] for event in _events(caplog, "scheduled_run_session_attached")
    ] == [session_id]


async def test_failed_startup_error_text_is_not_logged_as_an_attribute(store, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    secret = "token=sk-live-123 for alice@example.com"
    await lease.finish("failed", error=secret, error_code="host_offline")
    [ended] = _events(caplog, "scheduled_run_startup_ended")
    assert ended["error_code"] == "host_offline"
    assert all(secret not in str(value) for value in ended.values())
    assert store.list_runs(task.id)[0][0].error == secret


async def test_recovery_failure_after_stop_is_still_logged(store, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    clock.advance(120)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def failing_transition(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "transition_starting_run", failing_transition)
    scheduler = PersistentTaskScheduler(
        store, AsyncMock(), AsyncMock(return_value="running"), now=clock.now
    )
    try:
        await scheduler.poll_once()
        await asyncio.wait_for(entered.wait(), 10)
        # Stopping cancels the sweep while its shielded update is still running.
        await asyncio.wait_for(scheduler.stop(), 10)
        release.set()
        await poll_until_async(lambda: _events(caplog, "scheduled_run_recovered"))
        assert [event["outcome"] for event in _events(caplog, "scheduled_run_recovered")] == [
            "error"
        ]
    finally:
        release.set()
        await scheduler.stop()


async def test_failing_claim_log_still_starts_the_claimed_run(store, monkeypatch, caplog):
    from omnigent.server.scheduled import dispatch_scheduler

    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    original_info = dispatch_scheduler._logger.info

    def broken_info(message, *args, **kwargs):
        if kwargs.get("extra", {}).get("event_name") == "scheduled_run_claimed":
            raise RuntimeError("debug-log sink unavailable")
        return original_info(message, *args, **kwargs)

    monkeypatch.setattr(dispatch_scheduler._logger, "info", broken_info)

    async def fire(task, lease):
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        assert store.list_runs(task.id)[0][0].status == "running"
        assert "Could not log a scheduler event" in caplog.text
        assert "Could not prepare a scheduled run" not in caplog.text
    finally:
        await scheduler.stop()


async def test_event_records_keep_their_call_site(store, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)

    async def fire(task, lease):
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
    finally:
        await scheduler.stop()
    [claimed] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "scheduled_run_claimed"
    ]
    # Dashboards group by function name, so the guard must not replace the caller.
    assert claimed.funcName == "_claim_due"


async def test_changed_session_is_logged_again(store, caplog):
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(store)
    clock = FakeClock(task.next_run_at)
    run = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=None,
        lease_seconds=120,
    )
    lease = StartupLease(store, run, now=clock.now, lease_seconds=120)
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    await lease.attach_session(first)
    await lease.attach_session(first)
    await lease.attach_session(second)
    sessions = [event["session_id"] for event in _events(caplog, "scheduled_run_session_attached")]
    assert sessions == [first, second]
    assert store.list_runs(task.id)[0][0].conversation_id == second


# COUNT=1 is a one-time schedule such as a reminder, which the dispatcher's own
# validation must not pause as "fires only once".
@pytest.mark.parametrize("count", [1, 2])
async def test_finished_schedules_are_completed_and_not_rescanned(store, monkeypatch, count):
    store.configure_dispatch(False)
    ended = _task(store, "ended", rrule="FREQ=HOURLY;UNTIL=20200101T000000Z")
    store.configure_dispatch(True)
    counted = _task(store, "counted", rrule=f"FREQ=HOURLY;COUNT={count}")
    clock = FakeClock(counted.next_run_at)

    async def fire(task, lease):
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    try:
        for _ in range(4):
            await scheduler.poll_once()
            await _drain(scheduler)
            clock.advance(3600)
        assert store.get(ended.id).state == "completed"
        assert store.list_runs(ended.id)[0] == []
        assert store.get(counted.id).state == "completed"
        assert len(store.list_runs(counted.id)[0]) == count
        assert store.list_uninitialized_tasks() == []
    finally:
        await scheduler.stop()


def test_dispatch_hooks_replace_the_built_in_executor_only_as_a_whole() -> None:
    assert ScheduledTaskDispatchHooks().on_fire is None
    ScheduledTaskDispatchHooks(AsyncMock(), AsyncMock())
    with pytest.raises(ValueError, match="both on_fire and on_expired"):
        ScheduledTaskDispatchHooks(on_fire=AsyncMock())
    with pytest.raises(ValueError, match="both on_fire and on_expired"):
        ScheduledTaskDispatchHooks(on_expired=AsyncMock())
    # A replacement executor would silently ignore it.
    with pytest.raises(ValueError, match="fire_identity applies only"):
        ScheduledTaskDispatchHooks(AsyncMock(), AsyncMock(), fire_identity=AsyncMock())


@pytest.mark.parametrize("scoped", [False, True])
async def test_run_now_records_a_manual_run_that_the_next_poll_starts(store, scoped) -> None:
    task = store.update(_task(store).id, state="paused")
    if scoped:
        task = store.update(task.id, session_mode="continue", session_id=uuid.uuid4().hex)
    clock = FakeClock(task.created_at + 60)
    fired = []

    async def fire(snapshot, lease):
        fired.append((snapshot.state, lease.run))
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now, poll_seconds=3600)
    await scheduler.start()
    try:
        # Keep the background poll from consuming the run before these assertions.
        async with scheduler._poll_lock:
            run = await scheduler.run_now(
                task, authorized_session_id=task.session_id if scoped else None
            )
            assert run.status == "scheduled"
            assert scheduler._startups == {}
            assert fired == []
        await scheduler.poll_once()
        await _drain(scheduler)
    finally:
        await scheduler.stop()

    # Run now is a manual override: a paused task starts, under its own occurrence key.
    [(state, started)] = fired
    assert state == "paused"
    assert (started.id, started.status) == (run.id, "starting")
    assert started.trigger_key.startswith("manual:")
    from omnigent.server.scheduled.schedule import manual_session_id

    assert manual_session_id(started.trigger_key) == (task.session_id if scoped else None)
    assert started.host_id == occurrence_host_id(task, started.trigger_key)
    assert store.list_runs(task.id)[0][0].status == "running"
    assert store.get(task.id).next_run_at is None


@pytest.mark.parametrize("overlap_mode", ["allow", "skip"])
async def test_a_failed_startup_retries_on_the_next_poll(store, monkeypatch, overlap_mode) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, max_retries=1, overlap_mode=overlap_mode)
    clock = FakeClock(task.next_run_at)
    fired = []
    poll_over = asyncio.Event()

    async def fire(snapshot, lease):
        fired.append(lease.run.trigger_key)
        # Fails once this poll is over, so the retry it records is there for the next one.
        await poll_over.wait()
        await lease.finish("failed", error_code="host_offline", retryable=True)

    # The overlap check is for a due occurrence. Idle for this one; a second ask fails.
    unfinished = Mock(side_effect=store.has_unfinished_run)
    monkeypatch.setattr(store, "has_unfinished_run", unfinished)
    session_busy = AsyncMock(side_effect=[False])
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), session_busy=session_busy, now=clock.now
    )
    await scheduler.poll_once()
    poll_over.set()
    await _drain(scheduler)
    assert fired == [f"schedule:{task.next_run_at}"]

    # No time has passed: a retry is due as soon as it is recorded.
    await scheduler.poll_once()
    await _drain(scheduler)
    assert fired == [f"schedule:{task.next_run_at}", f"retry:1:schedule:{task.next_run_at}"]
    # Its one retry is used up.
    assert store.list_pending_runs() == []
    # The retry started without the check, whatever the mode.
    checks = int(overlap_mode == "skip")
    assert (unfinished.call_count, session_busy.await_count) == (checks, checks)


async def test_a_rate_limited_startup_starts_again_only_once_it_is_due(store, monkeypatch) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "deferred_start_delay_s", lambda attempt: 30)
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store)
    assert task.max_retries == 0
    clock = FakeClock(task.next_run_at)
    fired = []
    poll_over = asyncio.Event()

    async def fire(snapshot, lease):
        fired.append(lease.run.trigger_key)
        await poll_over.wait()
        if len(fired) == 1:
            await lease.finish("failed", error_code="rate_limited", retryable=True)
        else:
            await lease.finish("succeeded", conversation_id=uuid.uuid4().hex)

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    await scheduler.poll_once()
    poll_over.set()
    await _drain(scheduler)
    # Deferred outside max_retries, and due 30 s later: still waiting a second before that.
    clock.advance(29)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert fired == [f"schedule:{task.next_run_at}"]
    clock.advance(1)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert fired == [f"schedule:{task.next_run_at}", f"retry:1:schedule:{task.next_run_at}"]


@pytest.mark.parametrize(("found", "retried"), [("unsent", True), ("failed", False)])
async def test_recovery_retries_only_a_startup_whose_prompt_was_never_sent(
    store, monkeypatch, caplog, found, retried
) -> None:
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, max_retries=1)
    clock = FakeClock(task.next_run_at)

    async def fire(snapshot, lease):
        if lease.run.trigger_key.startswith("retry:"):
            # Due at once: the poll whose recovery records it may go on to start it.
            await lease.finish("failed", error_code="host_offline")
            return
        await asyncio.Event().wait()

    async def recover(run):
        return found

    scheduler = PersistentTaskScheduler(store, fire, recover, now=clock.now)
    await scheduler.poll_once()
    assert scheduler._recovery is not None
    await scheduler._recovery
    clock.advance(120)
    await scheduler.poll_once()
    await _drain(scheduler)

    runs = {run.trigger_key: run for run in store.list_runs(task.id)[0]}
    first = runs.pop(f"schedule:{task.next_run_at}")
    assert (first.status, first.error_code) == ("failed", "startup_expired")
    # "failed" covers a prompt the agent may have received; retrying could run it twice.
    assert list(runs) == ([f"retry:1:schedule:{task.next_run_at}"] if retried else [])
    assert [e["outcome"] for e in _events(caplog, "scheduled_run_recovered")] == ["failed"]


async def _start_running(_task, lease) -> None:
    await lease.finish("running")


@pytest.mark.parametrize(
    ("mode", "going", "starts"),
    [
        ("skip", "run", False),
        ("skip", "session", False),
        ("skip", "request", False),
        ("skip", None, True),
        ("queue", None, True),
        ("allow", "run", True),
        # A failed check starts the occurrence, as under ``allow``.
        ("skip", RuntimeError("activity unavailable"), True),
        ("queue", RuntimeError("activity unavailable"), True),
    ],
    ids=[
        "skip-run-going",
        "skip-session-busy",
        "skip-request-from-before-the-upgrade-waiting",
        "skip-idle",
        "queue-idle",
        "allow-run-going",
        "skip-check-fails",
        "queue-check-fails",
    ],
)
async def test_a_due_occurrence_follows_the_overlap_mode(
    store, monkeypatch, mode, going, starts
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTaskRun

    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode=mode)
    clock = FakeClock(task.next_run_at)
    # Asked only once no run of the task is unfinished; idle for the first occurrence.
    session_busy = AsyncMock(side_effect=[False, going if going != "session" else True])
    fire = AsyncMock(side_effect=_start_running)
    claims = Mock(side_effect=store.claim_scheduled_run)
    monkeypatch.setattr(store, "claim_scheduled_run", claims)
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), session_busy=session_busy, now=clock.now
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    [first] = store.list_runs(task.id)[0]
    if going != "run":
        store.update_run(first.id, status="succeeded", finished_at=int(clock.now()))
    requested = going == "request"
    if requested:
        # Run now, requested before runs recorded what started them: after the upgrade
        # it still waits to start, with no trigger kind.
        request = store.request_manual_run(
            store.get(task.id), now=int(clock.now()), trigger_key="manual:old", host_id=None
        )
        with store._session_immediate("test_request_from_before_trigger_kind") as session:
            session.execute(
                update(SqlScheduledTaskRun)
                .where(SqlScheduledTaskRun.id == request.id)
                .values(trigger_kind=None)
            )
    clock.advance(3600)
    await scheduler.poll_once()
    await _drain(scheduler)

    # The due occurrence is decided before the waiting request starts on the same poll.
    assert fire.await_count == 1 + int(starts) + int(requested)
    [second] = [
        run
        for run in store.list_runs(task.id)[0]
        if run.id != first.id and run.trigger_key != "manual:old"
    ]
    assert second.trigger_key == f"schedule:{task.next_run_at + 3600}"
    if starts:
        assert second.status == "running"
        # Its claim checks again only where the check ran and found nothing going.
        assert ("running_since" in claims.call_args.kwargs) == (mode != "allow" and going is None)
    else:
        assert (second.status, second.error_code) == ("skipped", "previous_run_active")
    # Either way the schedule moves on to its next occurrence.
    assert store.get(task.id).next_run_at == task.next_run_at + 7200
    # An unfinished run settles it before the session is asked.
    asked = 0 if mode == "allow" else 1 if going in ("run", "request") else 2
    assert session_busy.await_count == asked


async def test_stale_runs_do_not_keep_a_skip_automation_from_running(store, monkeypatch) -> None:
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import _RUNNING_RUN_READ_LIMIT

    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode="skip")
    clock = FakeClock(task.next_run_at)
    # Left ``running`` by runners that died, long past the stale-run age.
    for index in range(2 * _RUNNING_RUN_READ_LIMIT):
        store.create_run(uuid.uuid4().hex, task.id, "running", task.next_run_at - 30_000 - index)
    fire = AsyncMock(side_effect=_start_running)
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)

    await scheduler.poll_once()
    await _drain(scheduler)
    # Too many to read past, so the first poll neither skips nor starts the occurrence.
    assert fire.await_count == 0
    assert store.get(task.id).next_run_at == task.next_run_at
    await scheduler.poll_once()
    await _drain(scheduler)

    # Nobody opened the run history: the checks failed the stale runs themselves.
    runs = store.list_runs(task.id, limit=100)[0]
    assert fire.await_count == 1
    assert [run.status for run in runs if run.trigger_key is not None] == ["running"]
    assert {run.error_code for run in runs if run.trigger_key is None} == {"incomplete"}


async def test_a_run_that_ends_during_the_overlap_check_does_not_skip_its_successor(
    store, monkeypatch
) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode="skip", max_retries=1)
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    # A startup that outlasts the schedule's interval, as a sandbox launch can.
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), now=clock.now, lease_seconds=7200
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    [(_, lease)] = [call.args for call in fire.await_args_list]
    clock.advance(3600)
    unfinished = store.has_unfinished_run

    def fail_the_first_run_after_the_check(*args, **kwargs):
        going = unfinished(*args, **kwargs)
        # No retry: the occurrence now due takes its place.
        store.transition_starting_run(
            lease.run, now=clock.now, status="failed", error_code="host_offline", retryable=True
        )
        return going

    monkeypatch.setattr(store, "has_unfinished_run", fail_the_first_run_after_the_check)
    await scheduler.poll_once()
    monkeypatch.setattr(store, "has_unfinished_run", unfinished)

    # Skipping it too would leave the prompt unrun until the occurrence after it.
    assert [run.status for run in store.list_runs(task.id)[0]] == ["failed"]
    await scheduler.poll_once()
    await _drain(scheduler)
    assert fire.await_count == 2
    assert store.get(task.id).next_run_at == task.next_run_at + 7200


@pytest.mark.parametrize(("mode", "recorded"), [("skip", "skipped"), ("queue", "scheduled")])
async def test_a_run_that_starts_during_the_overlap_check_keeps_its_successor_from_starting(
    store, monkeypatch, mode, recorded
) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode=mode, max_retries=1)
    first = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 3600,
        host_id=task.host_id,
        lease_seconds=120,
    )
    store.transition_starting_run(
        first,
        now=lambda: task.next_run_at + 30,
        status="failed",
        error_code="host_offline",
        retryable=True,
    )
    [retry] = store.list_pending_runs()
    due = task.next_run_at + 3600
    clock = FakeClock(due)
    unfinished = store.has_unfinished_run

    def start_the_retry_after_the_check(*args, **kwargs):
        going = unfinished(*args, **kwargs)
        # Another replica, which read the clock a second earlier, starts the retry.
        store.claim_pending_run(retry, now=due - 1, lease_seconds=120)
        return going

    monkeypatch.setattr(store, "has_unfinished_run", start_the_retry_after_the_check)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    await scheduler.poll_once()
    monkeypatch.setattr(store, "has_unfinished_run", unfinished)
    await _drain(scheduler)

    # The claim saw the retry start, so the occurrence waits for the next poll, which skips
    # or queues it: the retry is still going.
    fire.assert_not_awaited()
    assert store.get(task.id).next_run_at == due
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    assert {run.trigger_key: run.status for run in store.list_runs(task.id)[0]} == {
        f"schedule:{task.next_run_at}": "failed",
        f"retry:1:schedule:{task.next_run_at}": "starting",
        f"schedule:{due}": recorded,
    }


def _unfinished_run_check(store, monkeypatch) -> Mock:
    """Make every task look busy, and return the check to see whether it was asked."""
    check = Mock(return_value=True)
    monkeypatch.setattr(store, "has_unfinished_run", check)
    return check


async def test_the_final_occurrence_starts_while_the_previous_run_is_going(
    store, monkeypatch
) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, rrule="FREQ=HOURLY;COUNT=1", overlap_mode="skip")
    clock = FakeClock(task.next_run_at)
    check = _unfinished_run_check(store, monkeypatch)
    fire = AsyncMock(side_effect=_start_running)
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    await scheduler.poll_once()
    await _drain(scheduler)

    # Skipping it would complete the automation without running it.
    [run] = store.list_runs(task.id)[0]
    assert run.status == "running"
    assert store.get(task.id).state == "completed"
    check.assert_not_called()


@pytest.mark.parametrize("kind", ["trigger", "reminder"])
async def test_only_a_scheduled_automation_follows_the_overlap_mode(
    store, monkeypatch, kind
) -> None:
    """A trigger has its own busy check, and a reminder fires once."""
    from datetime import timedelta

    from omnigent.tools.builtins.scheduled_tasks import reminder_rrule

    when = (datetime.now(UTC) + timedelta(hours=2)).replace(second=0, microsecond=0)
    settings = {
        "trigger": {"prompt": _TRIGGER_PROMPT},
        "reminder": {"rrule": reminder_rrule(when), "kind": "reminder"},
    }[kind]
    task = _task(
        store,
        session_mode="continue",
        session_id=uuid.uuid4().hex,
        overlap_mode="skip",
        **settings,
    )
    clock = FakeClock(task.next_run_at)
    check = _unfinished_run_check(store, monkeypatch)
    fire = AsyncMock(side_effect=_start_running)
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    await scheduler.poll_once()
    await _drain(scheduler)

    assert fire.await_count == 1
    check.assert_not_called()


@pytest.mark.parametrize(
    ("rrule", "awaits", "starts"),
    [
        ("FREQ=HOURLY", False, True),
        ("FREQ=HOURLY", True, False),
        # A schedule's last occurrence always starts, as under ``skip``.
        ("FREQ=HOURLY;COUNT=1", True, True),
        # A failed check starts the occurrence.
        ("FREQ=HOURLY", RuntimeError("activity unavailable"), True),
    ],
    ids=["session-idle", "awaiting-answer", "final-occurrence", "check-fails"],
)
async def test_an_allow_occurrence_is_skipped_while_its_session_awaits_an_answer(
    store, monkeypatch, rrule, awaits, starts
) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, rrule=rrule, session_mode="continue", session_id=uuid.uuid4().hex)
    clock = FakeClock(task.next_run_at)
    session_awaits = (
        AsyncMock(side_effect=awaits)
        if isinstance(awaits, Exception)
        else AsyncMock(return_value=awaits)
    )
    # A turn in progress is not checked for ``allow``: a prompt sent behind it still queues.
    session_busy = AsyncMock(return_value=True)
    fire = AsyncMock(side_effect=_start_running)
    scheduler = PersistentTaskScheduler(
        store,
        fire,
        AsyncMock(),
        session_busy=session_busy,
        session_awaits_answer=session_awaits,
        now=clock.now,
    )
    await scheduler.poll_once()
    await _drain(scheduler)

    [run] = store.list_runs(task.id)[0]
    session_busy.assert_not_awaited()
    if starts:
        assert (fire.await_count, run.status) == (1, "running")
    else:
        assert fire.await_count == 0
        assert (run.status, run.error_code) == ("skipped", "session_awaiting_answer")
        assert (run.trigger_key, store.get(task.id).next_run_at) == (
            f"schedule:{task.next_run_at}",
            task.next_run_at + 3600,
        )


@pytest.mark.parametrize("kind", ["new-session", "trigger", "reminder"])
async def test_only_an_automation_that_continues_a_session_checks_for_an_answer(
    store, monkeypatch, kind
) -> None:
    """A new session has no answer to wait on, a trigger checks its own, a reminder fires once."""
    from datetime import timedelta

    from omnigent.tools.builtins.scheduled_tasks import reminder_rrule

    when = (datetime.now(UTC) + timedelta(hours=2)).replace(second=0, microsecond=0)
    settings = {
        "new-session": {},
        "trigger": {
            "prompt": _TRIGGER_PROMPT,
            "session_mode": "continue",
            "session_id": uuid.uuid4().hex,
        },
        "reminder": {
            "rrule": reminder_rrule(when),
            "kind": "reminder",
            "session_mode": "continue",
            "session_id": uuid.uuid4().hex,
        },
    }[kind]
    task = _task(store, overlap_mode="allow", **settings)
    clock = FakeClock(task.next_run_at)
    session_awaits = AsyncMock(return_value=True)
    fire = AsyncMock(side_effect=_start_running)
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), session_awaits_answer=session_awaits, now=clock.now
    )
    await scheduler.poll_once()
    await _drain(scheduler)

    session_awaits.assert_not_awaited()
    assert fire.await_count == 1


def _queueing_scheduler(store, clock, busy, **kwargs):
    """A scheduler whose continued-session check answers ``busy()``, and its fire mock.

    With no run of the task unfinished, that check alone says whether the previous
    run is still going.
    """
    fire = AsyncMock(side_effect=_start_running)
    scheduler = PersistentTaskScheduler(
        store,
        fire,
        AsyncMock(),
        session_busy=AsyncMock(side_effect=lambda _task: busy()),
        now=clock.now,
        **kwargs,
    )

    async def poll() -> None:
        await scheduler.poll_once()
        await _drain(scheduler)

    return fire, poll


async def test_a_queued_occurrence_starts_once_the_previous_run_finishes(
    store, monkeypatch
) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode="queue")
    clock = FakeClock(task.next_run_at)
    busy = True
    fire, poll = _queueing_scheduler(store, clock, lambda: busy)

    await poll()
    fire.assert_not_awaited()
    # The next occurrence comes due while one is queued, and is skipped.
    clock.advance(3600)
    await poll()
    fire.assert_not_awaited()
    runs = {run.trigger_key: run for run in store.list_runs(task.id)[0]}
    first, second = f"schedule:{task.next_run_at}", f"schedule:{task.next_run_at + 3600}"
    assert runs[first].status == "scheduled"
    assert (runs[second].status, runs[second].error_code) == ("skipped", "queue_full")

    # The previous run finished as a third occurrence came due: the queued one goes first,
    # so the third is skipped rather than starting beside it.
    busy = False
    clock.advance(3600)
    await poll()
    [(_, lease)] = [call.args for call in fire.await_args_list]
    assert (lease.run.id, lease.run.trigger_key) == (runs[first].id, first)
    assert store.get_run(runs[first].id).status == "running"
    third = next(
        run
        for run in store.list_runs(task.id)[0]
        if run.trigger_key == f"schedule:{task.next_run_at + 7200}"
    )
    assert (third.status, third.error_code) == ("skipped", "queue_full")


@pytest.mark.parametrize("unblock", ["check-fails", "mode-changed"])
async def test_a_queued_occurrence_stops_waiting(store, monkeypatch, unblock) -> None:
    """A failed check starts it, and so does a mode that no longer queues."""
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode="queue")
    clock = FakeClock(task.next_run_at)
    fire, poll = _queueing_scheduler(store, clock, lambda: True)
    await poll()
    [queued] = store.list_runs(task.id)[0]
    assert queued.status == "scheduled"

    if unblock == "check-fails":
        monkeypatch.setattr(
            store, "has_unfinished_run", Mock(side_effect=RuntimeError("database unavailable"))
        )
    else:
        store.update(task.id, overlap_mode="allow")
    await poll()
    [(_, lease)] = [call.args for call in fire.await_args_list]
    assert lease.run.id == queued.id


async def test_a_queued_occurrence_is_checked_only_by_the_replica_that_owns_its_host(
    store, monkeypatch
) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode="queue")
    clock = FakeClock(task.next_run_at)
    _, poll = _queueing_scheduler(store, clock, lambda: True)
    await poll()
    assert len(store.list_pending_runs()) == 1

    read_task = Mock(side_effect=store.get_run_task)
    monkeypatch.setattr(store, "get_run_task", read_task)
    fire, poll_elsewhere = _queueing_scheduler(
        store, clock, lambda: False, owned_hosts=AsyncMock(return_value=[])
    )
    await poll_elsewhere()
    # Another replica's queued runs cost this one no reads each poll.
    read_task.assert_not_called()
    fire.assert_not_awaited()


async def test_a_queued_final_occurrence_starts_after_the_task_completes(
    store, monkeypatch
) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, rrule="FREQ=HOURLY;COUNT=1", overlap_mode="queue")
    clock = FakeClock(task.next_run_at)
    busy = True
    fire, poll = _queueing_scheduler(store, clock, lambda: busy)
    await poll()
    fire.assert_not_awaited()
    [queued] = store.list_runs(task.id)[0]
    assert (queued.status, store.get(task.id).state) == ("scheduled", "completed")

    busy = False
    await poll()
    [(_, lease)] = [call.args for call in fire.await_args_list]
    assert lease.run.id == queued.id


async def test_a_final_occurrence_finds_the_queue_full_like_any_other(store, monkeypatch) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, rrule="FREQ=HOURLY;COUNT=2", overlap_mode="queue")
    clock = FakeClock(task.next_run_at)
    busy = True
    fire, poll = _queueing_scheduler(store, clock, lambda: busy)
    await poll()
    clock.advance(3600)
    await poll()
    fire.assert_not_awaited()
    runs = {run.trigger_key: run for run in store.list_runs(task.id)[0]}
    queued = runs[f"schedule:{task.next_run_at}"]
    last = runs[f"schedule:{task.next_run_at + 3600}"]
    # One run waits at a time, so the queued occurrence is the schedule's last run.
    assert (queued.status, last.status, last.error_code) == ("scheduled", "skipped", "queue_full")
    assert store.get(task.id).state == "completed"

    busy = False
    await poll()
    [(_, lease)] = [call.args for call in fire.await_args_list]
    assert lease.run.id == queued.id


async def test_a_queued_occurrence_of_a_deleted_task_never_starts(store, monkeypatch) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode="queue")
    clock = FakeClock(task.next_run_at)
    fire, poll = _queueing_scheduler(store, clock, lambda: True)
    await poll()
    assert len(store.list_pending_runs()) == 1

    # The previous run is still going, but a deleted automation's queued run doesn't wait.
    store.update(task.id, state="deleted")
    await poll()
    fire.assert_not_awaited()
    assert store.list_pending_runs() == []
    assert store.list_runs(task.id)[0] == []


async def test_run_now_starts_while_the_previous_run_is_going(store, monkeypatch) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, overlap_mode="skip")
    clock = FakeClock(task.created_at + 60)
    check = _unfinished_run_check(store, monkeypatch)
    fire = AsyncMock(side_effect=_start_running)
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    run = await scheduler.run_now(task)
    await scheduler.poll_once()
    await _drain(scheduler)
    [(_, lease)] = [call.args for call in fire.await_args_list]
    assert lease.run.id == run.id
    check.assert_not_called()


async def test_run_now_waits_for_the_host_owner_to_start_it(store, monkeypatch) -> None:
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store)
    clock = FakeClock(task.created_at + 60)
    owned = False

    async def owned_hosts(keys):
        return keys if owned else []

    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), owned_hosts=owned_hosts, now=clock.now
    )
    run = await scheduler.run_now(task)
    assert run.status == "scheduled"
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()

    owned = True
    await scheduler.poll_once()
    await _drain(scheduler)
    [(snapshot, lease)] = [call.args for call in fire.await_args_list]
    assert (snapshot.id, lease.run.id) == (task.id, run.id)
    assert store.list_pending_runs() == []
    # Run now never moves the schedule of an active task.
    assert store.get(task.id).next_run_at == task.next_run_at


async def test_pending_runs_cost_each_poll_one_page_and_still_make_progress(store) -> None:
    # Each sandbox request has its own host, so ownership differs per request.
    task = _task(store, execution_target="managed_sandbox")
    clock = FakeClock(task.created_at + 60)

    def request(key):
        host_id = occurrence_host_id(task, key)
        return store.request_manual_run(
            task, now=task.created_at, trigger_key=key, host_id=host_id
        )

    unowned = [request(f"manual:{i}") for i in range(5)]
    owned = request("manual:owned")
    owned_host = owned.host_id
    pages = []
    list_pending_runs = store.list_pending_runs

    def recording_list(**kwargs):
        pages.append(kwargs["after"])
        return list_pending_runs(**kwargs)

    store.list_pending_runs = recording_list

    async def owned_hosts(keys):
        return [key for key in keys if key == owned_host]

    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), owned_hosts=owned_hosts, now=clock.now, batch_size=2
    )
    polls = 0
    while not fire.await_count:
        polls += 1
        assert polls <= 4
        pages.clear()
        await scheduler.poll_once()
        await _drain(scheduler)
        # Requests owned by other replicas never cost a poll more than one page.
        assert len(pages) == 1
    [(_snapshot, lease)] = [call.args for call in fire.await_args_list]
    assert lease.run.id == owned.id
    assert {run.id for run in list_pending_runs()} == {run.id for run in unowned}


async def test_run_now_moves_to_the_new_host_owner_after_a_target_change(store) -> None:
    task = _task(store, host_id=uuid.uuid4().hex, workspace="/repo")
    clock = FakeClock(task.created_at + 60)
    old_host = task.host_id
    asked = {"old": [], "new": []}
    fired = {"old": AsyncMock(), "new": AsyncMock()}
    new_host = None

    def replica(name, owns):
        async def owned_hosts(keys):
            asked[name].extend(keys)
            return [key for key in keys if owns(key)]

        return PersistentTaskScheduler(
            store, fired[name], AsyncMock(), owned_hosts=owned_hosts, now=clock.now
        )

    old_owner = replica("old", lambda host_id: host_id == old_host)
    new_owner = replica("new", lambda host_id: host_id == new_host)
    # Recorded on the old host; neither replica polls before the edit.
    run = await new_owner.run_now(task)
    assert run.host_id == old_host
    store.update(task.id, execution_target="managed_sandbox", host_id=None, workspace=None)
    new_host = sandbox_host_id(task.id, task.workspace_id, run.trigger_key)

    # The old owner's claim moves the request to the sandbox host instead of starting it.
    await old_owner.poll_once()
    await _drain(old_owner)
    await new_owner.poll_once()
    await _drain(new_owner)

    assert old_host in asked["old"]
    assert new_host in asked["new"]
    fired["old"].assert_not_awaited()
    [(snapshot, lease)] = [call.args for call in fired["new"].await_args_list]
    assert snapshot.execution_target == "managed_sandbox"
    assert (lease.run.id, lease.run.host_id) == (run.id, new_host)


async def test_a_continue_task_runs_where_its_session_host_is_not_the_workspace_owner(
    store, monkeypatch
) -> None:
    """Replica A holds the session's host and B owns the workspace key. Once the
    first run records the session, its host is pinned, so A claims every run."""
    _create_tasks_half_past_the_hour(monkeypatch)
    task = _task(store, "continue_unpinned", session_mode="continue")
    assert task.host_id is None
    session_host = uuid.uuid4().hex
    assert (
        store.adopt_session(task.id, uuid.uuid4().hex, snapshot=task, host_id=session_host)
        == "adopted"
    )
    task = store.get(task.id)
    clock = FakeClock(task.created_at + 60)
    fired = {"a": AsyncMock(), "b": AsyncMock()}

    def replica(name, owns):
        async def owned_hosts(keys):
            return [key for key in keys if owns(key)]

        return PersistentTaskScheduler(
            store, fired[name], AsyncMock(), owned_hosts=owned_hosts, now=clock.now
        )

    a = replica("a", lambda key: key == session_host)
    b = replica("b", lambda key: key == str(task.workspace_id))
    run = await b.run_now(task)
    await b.poll_once()
    await _drain(b)
    await a.poll_once()
    await _drain(a)

    fired["b"].assert_not_awaited()
    [(snapshot, lease)] = [call.args for call in fired["a"].await_args_list]
    assert (snapshot.session_id, lease.run.id, lease.run.host_id) == (
        task.session_id,
        run.id,
        session_host,
    )


async def test_claim_checks_ownership_once_per_page_with_workspace_fallback(store) -> None:
    host_id = uuid.uuid4().hex
    with workspace_scope(42):
        pinned = _task(store, "pinned", host_id=host_id)
        same_host = _task(store, "same-host", host_id=host_id)
        sandbox = _task(store, "sandbox", execution_target="managed_sandbox")
        # A legacy row with no pinned host is owned by its workspace's replica.
        hostless = _task(store, "hostless")
    assert hostless.host_id is None
    clock = FakeClock(max(t.next_run_at for t in (pinned, same_host, sandbox, hostless)))
    sandbox_key = occurrence_host_id(sandbox, scheduled_trigger_key(sandbox.next_run_at))
    calls = []

    async def owned(keys):
        calls.append(list(keys))
        # Unrequested keys are ignored.
        return [host_id, "42", "unrequested"]

    fired = []

    async def fire(task, lease):
        fired.append(task.name)
        await lease.finish("running")

    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), owned_hosts=owned, now=clock.now)
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
    finally:
        await scheduler.stop()
    assert calls == [sorted({host_id, sandbox_key, "42"})]
    assert sorted(fired) == ["hostless", "pinned", "same-host"]
    with workspace_scope(42):
        assert store.list_runs(sandbox.id)[0] == []
        assert store.list_runs(hostless.id)[0][0].host_id is None


async def test_recovery_ownership_lookup_is_bounded_and_retried(store, caplog) -> None:
    with workspace_scope(7):
        task = _task(store)
        clock = FakeClock(task.next_run_at)
        run = store.claim_scheduled_run(
            task,
            now=task.next_run_at,
            next_run_at=task.next_run_at + 3600,
            host_id=None,
            lease_seconds=120,
        )
    clock.advance(120)
    hang = True
    calls = []

    async def owned(keys):
        calls.append(list(keys))
        if hang:
            await asyncio.Event().wait()
        return keys

    recover = AsyncMock(return_value="failed")
    scheduler = PersistentTaskScheduler(
        store, AsyncMock(), recover, owned_hosts=owned, now=clock.now, recovery_seconds=1
    )
    try:
        await scheduler.poll_once()
        await _drain(scheduler)
        recover.assert_not_awaited()
        assert "Could not check which of 1 hosts this server owns" in caplog.text
        failures = _events(caplog, "scheduled_task_operation_failed")
        assert [event["operation"] for event in failures] == ["recovery"]
        hang = False
        await scheduler.poll_once()
        await _drain(scheduler)
        recover.assert_awaited_once_with(run)
    finally:
        await scheduler.stop()
    # The host-less run is keyed by its workspace.
    assert calls == [["7"], ["7"]]
    assert len(_events(caplog, "scheduled_task_operation_failed")) == 1
    with workspace_scope(7):
        assert store.list_runs(task.id)[0][0].status == "failed"


# Every read a poll makes to find work; none may run while dispatch is paused.
_DISPATCH_READS = (
    "list_uninitialized_tasks",
    "list_due_tasks",
    "list_pending_runs",
    "list_expired_starting_runs",
    "purge_deleted_tasks",
)


@pytest.mark.parametrize("check", ["returns_false", "raises"])
async def test_paused_dispatch_reads_nothing_and_resumes_without_catching_up(
    store, monkeypatch, caplog, check
) -> None:
    task = _task(store)
    clock = FakeClock(task.next_run_at + 7200)
    enabled = False
    fired = []

    async def fire(snapshot, lease):
        fired.append(lease.run)
        await lease.finish("running")

    def dispatch_enabled() -> bool:
        if not enabled and check == "raises":
            # A flag lookup that fails counts as off.
            raise RuntimeError("flag service unavailable")
        return enabled

    scheduler = PersistentTaskScheduler(
        store,
        fire,
        AsyncMock(),
        dispatch_enabled=dispatch_enabled,
        now=clock.now,
        poll_seconds=3600,
    )
    await scheduler.start()
    try:
        with (
            monkeypatch.context() as paused,
            caplog.at_level(logging.ERROR, logger=_SCHEDULER_LOGGER),
        ):
            for name in _DISPATCH_READS:
                paused.setattr(store, name, Mock(side_effect=AssertionError(name)))
            await scheduler.poll_once()
        failures = _events(caplog, "scheduled_task_operation_failed")
        assert [event["operation"] for event in failures] == (
            ["dispatch_check"] if check == "raises" else []
        )
        # Run now records the request but leaves it for a later poll.
        requested = await scheduler.run_now(task)
        assert requested.status == "scheduled"
        assert fired == []
        assert scheduler._recovery is None
        assert store.get(task.id).next_run_at == task.next_run_at

        enabled = True
        await scheduler.poll_once()
        await _drain(scheduler)
    finally:
        await scheduler.stop()

    # The overdue occurrence runs once, not once per missed hour, plus the request.
    scheduled = [run for run in fired if not run.trigger_key.startswith("manual:")]
    assert [run.scheduled_at for run in scheduled] == [task.next_run_at]
    assert [run.id for run in fired if run.trigger_key.startswith("manual:")] == [requested.id]
    assert store.get(task.id).next_run_at > clock.now()


async def test_live_poll_interval_overrides_poll_seconds(store, monkeypatch) -> None:
    polls = 0
    polled = asyncio.Event()

    async def poll_once() -> None:
        nonlocal polls
        polls += 1
        if polls == 3:
            polled.set()

    # With poll_seconds alone the loop would wait an hour after its first poll.
    scheduler = PersistentTaskScheduler(
        store, AsyncMock(), AsyncMock(), poll_interval=lambda: 0.01, poll_seconds=3600
    )
    monkeypatch.setattr(scheduler, "poll_once", poll_once)
    await scheduler.start()
    try:
        await asyncio.wait_for(polled.wait(), 10)
    finally:
        await scheduler.stop()


@pytest.mark.parametrize(
    "reading",
    [0.0, -1.0, float("nan"), float("inf"), RuntimeError("flag service unavailable")],
    ids=["zero", "negative", "nan", "infinite", "raises"],
)
def test_unusable_poll_interval_waits_poll_seconds(store, caplog, reading) -> None:
    readings = [reading, 7.0]

    def poll_interval() -> float:
        value = readings.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    scheduler = PersistentTaskScheduler(
        store, AsyncMock(), AsyncMock(), poll_interval=poll_interval, poll_seconds=30
    )
    with caplog.at_level(logging.WARNING, logger=_SCHEDULER_LOGGER):
        assert scheduler._next_poll_delay() == 30
    assert caplog.records
    # Only that wait falls back; the next reading applies again.
    assert scheduler._next_poll_delay() == 7.0


@pytest.mark.parametrize("execution_target", ["connected_host", "managed_sandbox"])
@pytest.mark.parametrize("session_mode", ["new", "continue"])
async def test_ten_minute_persisted_schedule_by_execution(store, session_mode, execution_target):
    store.configure_dispatch(False)
    task = _task(
        store,
        rrule="FREQ=MINUTELY;INTERVAL=10",
        session_mode=session_mode,
        execution_target=execution_target,
    )
    store.configure_dispatch(True)
    clock = FakeClock(task.created_at)

    async def fire(task, lease):
        await lease.finish("running")

    executor = AsyncMock(side_effect=fire)
    scheduler = PersistentTaskScheduler(
        store, executor, AsyncMock(return_value=None), now=clock.now
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    saved = store.get(task.id)
    assert task.next_run_at is None
    executor.assert_not_awaited()
    assert saved.state == "active"
    assert 0 < saved.next_run_at - clock.now() <= 600
    initialized_at = saved.next_run_at
    clock.advance(initialized_at - clock.now())
    await scheduler.poll_once()
    await _drain(scheduler)
    executor.assert_awaited_once()
    assert store.get(task.id).next_run_at == initialized_at + 600
    # A recreated scheduler dispatches the next persisted occurrence once.
    scheduler = PersistentTaskScheduler(
        store, executor, AsyncMock(return_value=None), now=clock.now
    )
    clock.advance(600)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert executor.await_count == 2


_TRIGGER_PROMPT = "This automation watches Slack and starts one Omnigent session per message."


async def test_busy_trigger_automation_skips_its_poll_without_a_run(store, caplog) -> None:
    caplog.set_level(logging.INFO, logger=_SCHEDULER_LOGGER)
    task = _task(
        store, rrule="FREQ=MINUTELY;INTERVAL=10", prompt=_TRIGGER_PROMPT, session_mode="continue"
    )
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    # The session went quiet 30 seconds ago, so it is checked again in 90.
    busy = AsyncMock(return_value=task.next_run_at + 90)
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(return_value=None), now=clock.now, busy_until=busy
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    busy.assert_awaited_once_with(task, task.next_run_at, TRIGGER_POLL_SECONDS)
    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    saved = store.get(task.id)
    assert saved.state == "active"
    assert saved.next_run_at == task.next_run_at + 90
    [skipped] = _events(caplog, "scheduled_run_skipped_busy")
    assert skipped["scheduled_at"] == task.next_run_at
    assert skipped["next_check_at"] == task.next_run_at + 90
    assert skipped["advanced"] is True


@pytest.mark.parametrize(
    "busy",
    [AsyncMock(return_value=None), AsyncMock(side_effect=RuntimeError("status unavailable"))],
    ids=["idle", "check-failed"],
)
async def test_trigger_automations_poll_every_two_minutes_whatever_their_schedule(
    store, busy
) -> None:
    task = _task(store, rrule="FREQ=HOURLY", prompt=_TRIGGER_PROMPT, session_mode="continue")
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(return_value=None), now=clock.now, busy_until=busy
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_awaited_once()
    [run] = store.list_runs(task.id)[0]
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at == task.next_run_at + TRIGGER_POLL_SECONDS


async def test_an_uninitialized_trigger_automation_polls_within_two_minutes(
    store, monkeypatch
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    # Half past the hour, so the hourly schedule's next occurrence is not sooner.
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: 1_800_000_000 + 30 * 60)
    store.configure_dispatch(False)
    task = _task(store, prompt=_TRIGGER_PROMPT, session_mode="continue")
    store.configure_dispatch(True)
    clock = FakeClock(task.created_at)
    scheduler = PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(return_value=None),
        now=clock.now,
        busy_until=AsyncMock(return_value=None),
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    assert store.get(task.id).next_run_at == task.created_at + TRIGGER_POLL_SECONDS


@pytest.mark.parametrize("busy_check", [True, False], ids=["busy-check", "no-busy-check"])
async def test_a_saved_trigger_polls_two_minutes_out_only_with_a_busy_check(
    store, busy_check, monkeypatch
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    # Half past the hour, so the hourly schedule's next occurrence is not sooner.
    clock = FakeClock(1_800_000_000 + 30 * 60)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock.now()))
    PersistentTaskScheduler(
        store,
        AsyncMock(),
        AsyncMock(return_value=None),
        busy_until=AsyncMock(return_value=None) if busy_check else None,
    )
    created = _task(store, prompt=_TRIGGER_PROMPT, session_mode="continue")
    clock.advance(60)
    store.update(created.id, state="paused")
    resumed = store.update(created.id, state="active")
    for saved, at in ((created, created.created_at), (resumed, resumed.updated_at)):
        if busy_check:
            assert saved.next_run_at == at + TRIGGER_POLL_SECONDS
        else:
            # Without a busy check, the hourly saved schedule still applies.
            assert saved.next_run_at == next_scheduled_time(saved, at)


def _last_occurrence(task) -> int:
    last, after = None, task.created_at
    while (occurrence := next_scheduled_time(task, after)) is not None:
        last, after = occurrence, occurrence
    assert last is not None
    return last


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "busy"])
@pytest.mark.parametrize("end", ["COUNT=2", "UNTIL"])
async def test_a_trigger_still_ends_when_its_saved_schedule_does(store, end, busy) -> None:
    if end == "UNTIL":
        until = datetime.fromtimestamp(int(time.time()) + 25 * 60, UTC)
        end = "UNTIL=" + until.strftime("%Y%m%dT%H%M%SZ")
    rrule = f"FREQ=MINUTELY;INTERVAL=10;{end}"
    task = _task(store, rrule=rrule, prompt=_TRIGGER_PROMPT, session_mode="continue")
    last = _last_occurrence(task)
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    # A busy session is always checked again two minutes later.
    check = AsyncMock(side_effect=lambda task, now, recheck_s: now + recheck_s if busy else None)
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(return_value=None), now=clock.now, busy_until=check
    )
    for _ in range(25):
        await scheduler.poll_once()
        await _drain(scheduler)
        clock.advance(TRIGGER_POLL_SECONDS)
    saved = store.get(task.id)
    assert saved.state == "completed"
    assert saved.next_run_at is None
    runs = store.list_runs(task.id)[0]
    # Nothing polls after the schedule's last occurrence, which is sent even while busy.
    assert max(run.scheduled_at for run in runs) == last
    if busy:
        assert [run.scheduled_at for run in runs] == [last]
    else:
        assert len(runs) > 2


async def test_other_continued_sessions_keep_their_schedule_and_send_while_busy(store) -> None:
    task = _task(store, rrule="FREQ=MINUTELY;INTERVAL=10", session_mode="continue")
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    busy = AsyncMock(return_value=task.next_run_at + 90)
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(return_value=None), now=clock.now, busy_until=busy
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    busy.assert_not_awaited()
    fire.assert_awaited_once()
    [run] = store.list_runs(task.id)[0]
    assert run.scheduled_at == task.next_run_at
    assert store.get(task.id).next_run_at == task.next_run_at + 600


async def test_without_a_busy_check_a_trigger_keeps_its_saved_schedule(store) -> None:
    task = _task(
        store, rrule="FREQ=MINUTELY;INTERVAL=10", prompt=_TRIGGER_PROMPT, session_mode="continue"
    )
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(return_value=None), now=clock.now)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_awaited_once()
    assert store.get(task.id).next_run_at == task.next_run_at + 600


def _timer_task(
    store: SqlAlchemyScheduledTaskStore,
    seed: str,
    *,
    repeat: bool,
    interval: int,
    first_run_at: int,
):
    """Save a ``sys_timer_set`` timer as its route does: first firing at *first_run_at*."""
    return _task(
        store,
        seed,
        timer_rule(interval, repeat=repeat),
        "[System: timer fired]",
        session_mode="continue",
        session_id=uuid.uuid4().hex,
        first_run_at=first_run_at,
        kind="timer",
        schedule_anchor=first_run_at - interval,
    )


async def test_a_timer_ticks_on_its_own_interval_below_the_automation_minimum(store) -> None:
    task = _timer_task(store, "fast_timer", repeat=True, interval=5, first_run_at=1_800_000_000)
    # The poll comes 12 seconds late, so two ticks were missed meanwhile.
    clock = FakeClock(task.next_run_at + 12)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(return_value=None), now=clock.now)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_awaited_once()
    [run] = store.list_runs(task.id)[0]
    assert run.scheduled_at == task.next_run_at
    saved = store.get(task.id)
    # Not paused for its five-second interval; missed ticks are skipped, the phase kept.
    assert (saved.state, saved.next_run_at) == ("active", task.next_run_at + 15)


@pytest.mark.parametrize("repeat", [True, False], ids=["repeating", "one_shot"])
async def test_a_busy_session_never_holds_back_a_timer(store, repeat: bool) -> None:
    """A tick that lands mid-turn joins it, as a message would; only triggers wait."""
    task = _timer_task(
        store, f"busy_timer_{repeat}", repeat=repeat, interval=120, first_run_at=1_800_000_000
    )
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    busy = AsyncMock(return_value=task.next_run_at + 120)
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(return_value=None), now=clock.now, busy_until=busy
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    busy.assert_not_awaited()
    fire.assert_awaited_once()


async def test_an_event_task_skips_its_rule_and_runs_its_event_runs(store) -> None:
    from omnigent.server.scheduled.schedule import event_trigger_key
    from omnigent.server.scheduled.session_triggers import EVENT_TRIGGER_RULE

    clock = FakeClock(1_800_000_000)
    task = store.create(
        uuid.uuid4().hex,
        "watcher",
        "prompt",
        EVENT_TRIGGER_RULE,
        None,
        uuid.uuid4().hex,
        "UTC",
        trigger_config={"provider": "omnigent", "events": ["turn.completed"]},
    )
    assert task.next_run_at is not None
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(store, fire, AsyncMock(), now=clock.now)
    # The rule's occurrence comes due: it is passed over without a run.
    clock.advance(task.next_run_at - int(clock.now()) + 1)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    stored = store.get(task.id)
    assert stored.next_run_at > task.next_run_at
    assert store.list_runs(task.id)[0] == []
    # An event's run starts like a Run now request.
    key = event_trigger_key("omnigent", "s1")
    assert (
        store.record_event_run(
            stored,
            now=int(clock.now()),
            trigger_key=key,
            host_id=occurrence_host_id(stored, key),
            max_runs_per_minute=10,
        )
        == "recorded"
    )
    await scheduler.poll_once()
    await _drain(scheduler)
    [(_, lease)] = [call.args for call in fire.await_args_list]
    assert lease.run.trigger_key == key


@pytest.mark.parametrize("off_for", ["deployment", "owner"])
async def test_a_factory_manager_records_no_runs_while_factory_is_off(
    store, db_uri, off_for
) -> None:
    from types import SimpleNamespace

    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.server.scheduled.fire import build_busy_until
    from tests._helpers.statements import is_write_statement, recorded_statements

    prompt = manager_configuration(uuid.uuid4().hex, uuid.uuid4().hex, "C0EXAMPLE")["prompt"]
    task = _task(
        store,
        rrule="FREQ=HOURLY",
        prompt=prompt,
        session_mode="continue",
        session_id=uuid.uuid4().hex,
    )
    factory_on = False
    # Off for the owner only: the deployment could still have Factory on for others.
    factory = SimpleNamespace(
        may_be_enabled=lambda: factory_on or off_for == "owner",
        enabled_for=lambda owner: factory_on and owner == task.user_id,
    )
    deps = SimpleNamespace(
        app_state=SimpleNamespace(factory=factory),
        conversation_store=Mock(get_session_activity=Mock(return_value={})),
        scheduled_task_store=store,
    )
    clock = FakeClock(task.next_run_at)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store,
        fire,
        AsyncMock(return_value=None),
        now=clock.now,
        busy_until=build_busy_until(deps),  # type: ignore[arg-type]
    )
    polls = 5
    with recorded_statements(db_uri) as statements:
        for _ in range(polls):
            await scheduler.poll_once()
            await _drain(scheduler)
            clock.advance(TRIGGER_POLL_SECONDS)
    fire.assert_not_awaited()
    assert store.list_runs(task.id)[0] == []
    writes = [sql for sql in statements if is_write_statement(sql)]
    # Each poll only moves the task's next poll on; no run is recorded.
    assert [sql for sql in writes if "scheduled_task_runs" in sql] == []
    assert len(writes) == polls

    # Turned back on, the next poll fires as usual.
    factory_on = True
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_awaited_once()
    assert len(store.list_runs(task.id)[0]) == 1


def _continuing_event_task(store):
    from omnigent.server.scheduled.session_triggers import EVENT_TRIGGER_RULE

    return store.create(
        uuid.uuid4().hex,
        "main",
        "prompt",
        EVENT_TRIGGER_RULE,
        None,
        uuid.uuid4().hex,
        "UTC",
        host_id=uuid.uuid4().hex,
        session_mode="continue",
        session_id=uuid.uuid4().hex,
        trigger_config={"provider": "omnigent", "events": ["turn.completed"]},
    )


def _record_events(store, task, occurrences, at):
    from omnigent.server.scheduled.schedule import event_trigger_key

    outcomes = store.record_event_runs(
        task,
        events=[(event_trigger_key("omnigent", o), at) for o in occurrences],
        now=at,
        max_runs_per_minute=60,
    )
    assert set(outcomes.values()) == {"recorded"}


async def test_events_wait_while_the_continued_session_is_busy_then_go_out_together(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled import session_triggers
    from omnigent.server.scheduled.dispatch_scheduler import EVENT_HOLD_MAX_SECONDS

    monkeypatch.setattr(session_triggers, "enabled", lambda: True)
    clock = FakeClock(1_800_000_000)
    task = _continuing_event_task(store)
    busy = True
    session_busy = AsyncMock(side_effect=lambda _task: busy)
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), session_busy=session_busy, groups_events=True, now=clock.now
    )
    _record_events(store, task, ["s1", "s2", "s3"], int(clock.now()))
    claim = store.claim_pending_event_runs
    claims: list[str] = []

    def counting_claim(run, **kwargs):
        claims.append(run.id)
        return claim(run, **kwargs)

    store.claim_pending_event_runs = counting_claim

    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    # The session is read once a poll for the task, not once per event.
    assert session_busy.await_count == 1
    assert len(store.list_pending_runs()) == 3

    # Once the session is free, one startup delivers all three.
    busy = False
    await scheduler.poll_once()
    await _drain(scheduler)
    [(_, lease)] = [call.args for call in fire.await_args_list]
    assert len([lease.run, *lease.followers]) == 3
    assert store.list_pending_runs() == []
    # The runs that joined it in this poll were not claimed again on their own.
    assert len(claims) == 1

    # Held no longer than the limit, even while the session stays busy.
    busy = True
    fire.reset_mock()
    _record_events(store, task, ["s4"], int(clock.now()))
    clock.advance(EVENT_HOLD_MAX_SECONDS - 1)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_not_awaited()
    clock.advance(1)
    await scheduler.poll_once()
    await _drain(scheduler)
    fire.assert_awaited_once()


def _delivering_scheduler(store, clock, monkeypatch, busy, fire):
    from omnigent.server.scheduled import session_triggers

    monkeypatch.setattr(session_triggers, "enabled", lambda: True)
    return PersistentTaskScheduler(
        store,
        fire,
        AsyncMock(),
        session_busy=AsyncMock(side_effect=lambda _task: busy()),
        groups_events=True,
        now=clock.now,
    )


async def test_a_second_group_waits_for_the_first_to_show_in_its_session(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled.dispatch_scheduler import (
        EVENT_GROUP_LIMIT,
        EVENT_HANDOFF_SECONDS,
        EVENT_HOLD_MAX_SECONDS,
    )

    clock = FakeClock(1_800_000_000)
    task = _continuing_event_task(store)
    busy = False
    sent: list[int] = []

    async def deliver(_task, lease) -> None:
        sent.append(len([lease.run, *lease.followers]))
        await lease.finish("succeeded", conversation_id=task.session_id)

    scheduler = _delivering_scheduler(store, clock, monkeypatch, lambda: busy, deliver)
    _record_events(store, task, [f"s{i}" for i in range(EVENT_GROUP_LIMIT + 1)], int(clock.now()))

    # Idle: the first 50 go out in one prompt, and the last waits for that turn.
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [EVENT_GROUP_LIMIT]
    assert len(store.list_pending_runs()) == 1
    # The session doesn't show the turn yet: the prompt may still be on its way in.
    clock.advance(EVENT_HANDOFF_SECONDS - 1)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [EVENT_GROUP_LIMIT]
    # Then it does, and the last waits as for any busy session.
    busy = True
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [EVENT_GROUP_LIMIT]
    # The turn ends: it goes out.
    busy = False
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [EVENT_GROUP_LIMIT, 1]

    # A session that never shows the turn holds the next event no longer than the
    # handoff, and a busy one no longer than the limit.
    _record_events(store, task, ["t1"], int(clock.now()))
    clock.advance(EVENT_HANDOFF_SECONDS)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [EVENT_GROUP_LIMIT, 1, 1]
    busy = True
    _record_events(store, task, ["t2"], int(clock.now()))
    clock.advance(EVENT_HOLD_MAX_SECONDS)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [EVENT_GROUP_LIMIT, 1, 1, 1]

    # The prompt goes in, but recording that is slow. The next event's wait runs from
    # when the prompt went in, not from the write, and ends once the session shows
    # the turn.
    busy = False
    clock.advance(EVENT_HANDOFF_SECONDS)
    written = threading.Event()
    transition = store.transition_starting_run

    def slow_write(run, **kwargs):
        if kwargs.get("status") == "succeeded":
            written.wait(10)
        return transition(run, **kwargs)

    store.transition_starting_run = slow_write
    try:
        _record_events(store, task, ["u1"], int(clock.now()))
        await scheduler.poll_once()
        await poll_until_async(lambda: len(sent) == 5)
        _record_events(store, task, ["u2"], int(clock.now()))
        clock.advance(EVENT_HANDOFF_SECONDS - 1)
        await scheduler.poll_once()
        assert len(sent) == 5
        clock.advance(1)
        await scheduler.poll_once()
        await poll_until_async(lambda: len(sent) == 6)
        # u1's write is still under way; u2's prompt is in, and the session shows it.
        _record_events(store, task, ["u3"], int(clock.now()))
        busy = True
        await scheduler.poll_once()
        assert len(sent) == 6
        busy = False
        await scheduler.poll_once()
        await poll_until_async(lambda: len(sent) == 7)
        assert not written.is_set()
        delivered_at = clock.now()
        # The writes finish later; they don't start the handoff over.
        clock.advance(10)
    finally:
        written.set()
        store.transition_starting_run = transition
    await _drain(scheduler)
    assert scheduler._delivering[(task.workspace_id, task.id)].handoff_ends == (
        delivered_at + EVENT_HANDOFF_SECONDS
    )


async def test_no_second_prompt_while_a_group_is_starting(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled.dispatch_scheduler import EVENT_HANDOFF_SECONDS

    clock = FakeClock(1_800_000_000)
    task = _continuing_event_task(store)
    outcome = "succeeded"
    released = asyncio.Event()
    sent: list[int] = []

    async def slow_deliver(_task, lease) -> None:
        sent.append(len([lease.run, *lease.followers]))
        await released.wait()
        if outcome == "failed before sending":
            await lease.finish("failed", error="host offline", error_code="host_offline")
            return
        await lease.begin_dispatch()
        if outcome == "timed out after sending":
            # The session may have taken the prompt before the send timed out.
            raise TimeoutError("the runner didn't answer")
        await lease.finish("succeeded", conversation_id=task.session_id)

    scheduler = _delivering_scheduler(store, clock, monkeypatch, lambda: False, slow_deliver)
    _record_events(store, task, ["s1"], int(clock.now()))
    await scheduler.poll_once()
    await poll_until_async(lambda: sent == [1])
    # More events arrive while the first is still starting: neither a wake's pass nor a
    # poll sends them.
    _record_events(store, task, ["s2"], int(clock.now()))
    await scheduler._claim_pending_once()
    await scheduler.poll_once()
    assert sent == [1]
    # Delivered, but the session doesn't show the turn yet: still not.
    released.set()
    await _drain(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [1]
    clock.advance(EVENT_HANDOFF_SECONDS)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [1, 1]

    # A startup that failed before its dispatch began sent nothing: the next goes at once.
    outcome = "failed before sending"
    released = asyncio.Event()
    clock.advance(EVENT_HANDOFF_SECONDS)
    _record_events(store, task, ["s3"], int(clock.now()))
    await scheduler.poll_once()
    await poll_until_async(lambda: sent == [1, 1, 1])
    released.set()
    await _drain(scheduler)
    # One whose dispatch began may have delivered, whatever it recorded after: here the
    # send timed out with no outcome. The next waits through the handoff.
    outcome = "timed out after sending"
    released = asyncio.Event()
    _record_events(store, task, ["s4"], int(clock.now()))
    await scheduler.poll_once()
    await poll_until_async(lambda: sent == [1, 1, 1, 1])
    released.set()
    await _drain(scheduler)
    outcome = "succeeded"
    _record_events(store, task, ["s5"], int(clock.now()))
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [1, 1, 1, 1]
    clock.advance(EVENT_HANDOFF_SECONDS)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [1, 1, 1, 1, 1]
    # Stopping forgets a handoff still under way.
    assert scheduler._delivering
    await scheduler.stop()
    assert scheduler._delivering == {}


async def test_a_task_starts_one_group_at_a_time_whatever_its_events_age(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled.dispatch_scheduler import (
        EVENT_GROUP_LIMIT,
        EVENT_HOLD_MAX_SECONDS,
    )

    clock = FakeClock(1_800_000_000)
    task = _continuing_event_task(store)
    busy = True
    prepared = asyncio.Event()
    sent: list[int] = []

    async def deliver(_task, lease) -> None:
        sent.append(len([lease.run, *lease.followers]))
        if len(sent) == 1:
            # The first group is still preparing; then it fails before dispatch.
            await prepared.wait()
            await lease.finish("failed", error="host offline", error_code="host_offline")
            return
        await lease.begin_dispatch()
        await lease.finish("succeeded", conversation_id=task.session_id)

    scheduler = _delivering_scheduler(store, clock, monkeypatch, lambda: busy, deliver)
    # Events past the 5-minute limit, while the session is busy: they go anyway, but
    # as one group, and the one left over waits for that group's startup.
    _record_events(
        store,
        task,
        [f"old{i}" for i in range(EVENT_GROUP_LIMIT + 1)],
        int(clock.now()) - EVENT_HOLD_MAX_SECONDS - 1,
    )
    await scheduler.poll_once()
    await poll_until_async(lambda: sent == [EVENT_GROUP_LIMIT])
    assert len(store.list_pending_runs()) == 1
    # The session is free and a fresh event arrives: it waits for that startup too.
    busy = False
    _record_events(store, task, ["fresh"], int(clock.now()))
    await scheduler.poll_once()
    await scheduler._claim_pending_once()
    assert sent == [EVENT_GROUP_LIMIT]
    assert len(store.list_pending_runs()) == 2
    # The startup fails before its dispatch: the next group starts with both.
    prepared.set()
    await _drain(scheduler)
    await scheduler.poll_once()
    await _drain(scheduler)
    assert sent == [EVENT_GROUP_LIMIT, 2]


async def test_events_left_pending_while_triggers_are_off_go_to_their_skip_unread(
    store, db_uri
) -> None:
    from omnigent.server.scheduled import session_triggers
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests._helpers.statements import recorded_statements

    # The server's own switch, turned off after the events were recorded.
    session_triggers.configure(
        store, SqlAlchemyConversationStore(db_uri), None, is_enabled=lambda: False
    )
    try:
        clock = FakeClock(1_800_000_000)
        task = _continuing_event_task(store)
        session_busy = AsyncMock(return_value=True)
        fire = AsyncMock()
        scheduler = PersistentTaskScheduler(
            store,
            fire,
            AsyncMock(),
            session_busy=session_busy,
            groups_events=True,
            now=clock.now,
        )
        _record_events(store, task, ["s1", "s2"], int(clock.now()))

        with recorded_statements(db_uri) as statements:
            await scheduler.poll_once()
            await _drain(scheduler)
        # Each is claimed alone, at once, for its fire to skip, without reading the session.
        session_busy.assert_not_awaited()
        leases = [call.args[1] for call in fire.await_args_list]
        assert [lease.followers for lease in leases] == [[], []]
        assert sorted(run.status for run in store.list_runs(task.id)[0]) == ["starting"] * 2
        # Nothing looked for runs to claim together: no read of the task's waiting retries
        # or of its other pending runs.
        assert not [sql for sql in statements if "trigger_kind" in sql.split("WHERE", 1)[-1]]
    finally:
        session_triggers.configure(None)


async def test_a_wake_claims_pending_runs_without_a_full_poll(
    store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled import session_triggers

    monkeypatch.setattr(session_triggers, "enabled", lambda: True)
    clock = FakeClock(1_800_000_000)
    task = _continuing_event_task(store)
    # Due tasks on a host another server owns: only a full poll reads them.
    foreign = uuid.uuid4().hex
    for index in range(3):
        due = _task(store, f"foreign-{index}", host_id=foreign)
        assert due.next_run_at is not None and due.next_run_at <= clock.now()

    async def owned_hosts(keys):
        return [key for key in keys if key != foreign]

    due_reads: list[None] = []
    list_due = store.list_due_tasks

    def counting_list_due(*args, **kwargs):
        due_reads.append(None)
        return list_due(*args, **kwargs)

    store.list_due_tasks = counting_list_due
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), owned_hosts=owned_hosts, now=clock.now, poll_seconds=3_600
    )
    await scheduler.start()
    try:
        # Include the initial poll's final page before counting the wake's reads.
        await poll_until_async(lambda: due_reads, timeout_s=10)
        async with scheduler._poll_lock:
            polled = len(due_reads)
        _record_events(store, task, ["s1"], int(clock.now()))
        # Woken from another thread, as the trigger worker does.
        await asyncio.to_thread(scheduler.wake)
        await poll_until_async(lambda: fire.await_count == 1, timeout_s=10)
        # The wake claimed the event, and read no due tasks.
        assert len(due_reads) == polled
    finally:
        await scheduler.stop()
    [run] = store.list_runs(task.id)[0]
    assert run.status == "starting"


async def test_a_wake_queued_before_triggers_were_turned_off_reads_nothing(store) -> None:
    from omnigent.server.scheduled import session_triggers

    clock = FakeClock(1_800_000_000)
    task = _continuing_event_task(store)
    enabled = True
    session_triggers.configure(store, None, None, is_enabled=lambda: enabled)
    pending_reads: list[None] = []
    list_pending = store.list_pending_runs

    def counting_list_pending(*args, **kwargs):
        pending_reads.append(None)
        return list_pending(*args, **kwargs)

    store.list_pending_runs = counting_list_pending
    fire = AsyncMock()
    scheduler = PersistentTaskScheduler(
        store, fire, AsyncMock(), now=clock.now, poll_seconds=3_600
    )
    wake_pass = scheduler._claim_pending_once
    wake_pass_queued, wake_pass_done = asyncio.Event(), asyncio.Event()

    async def observed_wake_pass():
        wake_pass_queued.set()
        await wake_pass()
        wake_pass_done.set()

    scheduler._claim_pending_once = observed_wake_pass
    try:
        await scheduler.start()
        # The first poll runs at start and reads pending runs under the lock; the next
        # is an hour away.
        await poll_until_async(lambda: pending_reads)
        # A poll holds the lock while an event wakes the scheduler, and triggers are
        # turned off before the wake's pass gets it.
        async with scheduler._poll_lock:
            pending_reads.clear()
            _record_events(store, task, ["s1"], int(clock.now()))
            await asyncio.to_thread(scheduler.wake)
            await asyncio.wait_for(wake_pass_queued.wait(), 10)
            enabled = False
        await asyncio.wait_for(wake_pass_done.wait(), 10)
        assert pending_reads == []
        fire.assert_not_awaited()
    finally:
        await scheduler.stop()
        session_triggers.configure(None)
    [run] = store.list_runs(task.id)[0]
    assert run.status == "scheduled"


def _claimed_group(store, clock, occurrences):
    task = _continuing_event_task(store)
    _record_events(store, task, occurrences, int(clock.now()))
    first = sorted(store.list_pending_runs(), key=lambda run: (run.scheduled_at, run.id))[0]
    claimed = store.claim_pending_event_runs(
        first, now=int(clock.now()), lease_seconds=120, limit=50
    )
    assert claimed is not None
    return claimed


async def test_leaving_the_leading_run_out_waits_for_a_renewal_under_way(store) -> None:
    clock = FakeClock(1_800_000_000)
    task, leader, followers = _claimed_group(store, clock, ["s1", "s2", "s3"])
    lease = StartupLease(store, leader, now=clock.now, lease_seconds=120, followers=followers)
    renew = store.renew_starting_run
    entered, release = threading.Event(), threading.Event()

    def slow_renew(*args, **kwargs):
        entered.set()
        release.wait(10)
        return renew(*args, **kwargs)

    store.renew_starting_run = slow_renew
    clock.advance(30)
    renewal = asyncio.create_task(lease.check())
    await asyncio.to_thread(entered.wait, 10)
    left_out = asyncio.create_task(
        lease.leave_out([leader], error="moved", error_code="event_out_of_scope")
    )
    await asyncio.sleep(0.05)
    assert not left_out.done()
    release.set()
    await asyncio.gather(renewal, left_out)

    # The run that took over is the one the lease now renews, with the renewed lease.
    assert lease.run.id == followers[0].id
    assert [run.id for run in lease.followers] == [followers[1].id]
    runs = {run.id: run for run in store.list_runs(task.id)[0]}
    assert (runs[leader.id].status, runs[leader.id].error_code) == (
        "skipped",
        "event_out_of_scope",
    )
    assert lease.run.lease_expires_at == runs[followers[0].id].lease_expires_at
    await lease.check()


async def test_a_lost_lease_stops_leaving_the_leading_run_out(store) -> None:
    clock = FakeClock(1_800_000_000)
    _, leader, followers = _claimed_group(store, clock, ["s1", "s2"])
    lease = StartupLease(store, leader, now=clock.now, lease_seconds=120, followers=followers)
    # Recovery took the run after its lease expired.
    clock.advance(200)
    store.transition_starting_run(leader, now=clock.now, status="failed", expired=True)
    with pytest.raises(StartupLeaseLost):
        await lease.leave_out([leader], error="moved", error_code="event_out_of_scope")


async def test_a_fire_that_sends_one_event_gets_each_event_run_alone(store, db_uri) -> None:
    from omnigent.server.scheduled import session_triggers
    from omnigent.server.scheduled.dispatch_scheduler import ScheduledTaskDispatchHooks
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    clock = FakeClock(1_800_000_000)
    task = _continuing_event_task(store)
    delivered: list[str] = []

    first_finished = asyncio.Event()

    async def send_one(_task, lease) -> None:
        # A custom executor from before groups: it sends the run it was given. The two
        # startups run side by side; the second delivery waits for the first to finish,
        # the order a slow run can take, so only this run's own state is checked.
        assert lease.followers == []
        if delivered:
            await first_finished.wait()
        [own] = [r for r in store.list_runs(task.id)[0] if r.id == lease.run.id]
        # Nothing finished it before its own delivery, as a group's outcome would.
        assert own.status == "starting"
        delivered.append(lease.run.trigger_key)
        await lease.finish("succeeded", conversation_id=task.session_id)
        first_finished.set()

    hooks = ScheduledTaskDispatchHooks(send_one, AsyncMock())
    session_triggers.configure(
        store, SqlAlchemyConversationStore(db_uri), None, is_enabled=lambda: True
    )
    try:
        scheduler = PersistentTaskScheduler(
            store,
            hooks.on_fire,
            hooks.on_expired,
            session_busy=AsyncMock(return_value=False),
            groups_events=hooks.groups_events,
            now=clock.now,
        )
        _record_events(store, task, ["s1", "s2"], int(clock.now()))
        await scheduler.poll_once()
        await _drain(scheduler)
    finally:
        session_triggers.configure(None)
    runs = store.list_runs(task.id)[0]
    assert sorted(delivered) == sorted(r.trigger_key for r in runs)
    assert [r.status for r in runs] == ["succeeded", "succeeded"]
    assert ScheduledTaskDispatchHooks().groups_events
    assert ScheduledTaskDispatchHooks(
        send_one, AsyncMock(), delivers_event_groups=True
    ).groups_events


async def test_wakes_do_not_put_off_the_periodic_poll(store) -> None:
    clock = FakeClock(1_800_000_000)
    due_reads: list[float] = []
    list_due = store.list_due_tasks

    def counting_list_due(*args, **kwargs):
        due_reads.append(time.monotonic())
        return list_due(*args, **kwargs)

    store.list_due_tasks = counting_list_due
    scheduler = PersistentTaskScheduler(
        store, AsyncMock(), AsyncMock(), now=clock.now, poll_seconds=0.5
    )
    await scheduler.start()
    try:
        await poll_until_async(lambda: due_reads, timeout_s=10)
        started = time.monotonic()
        # Woken more often than it polls, it still polls on its interval.
        while time.monotonic() - started < 1.6:
            scheduler.wake()
            await asyncio.sleep(0.05)
    finally:
        await scheduler.stop()
    assert len([at for at in due_reads if at >= started]) >= 2


async def _failing_polls(
    store, db_uri, task, failure_backoff, *, count, error_code="launch_failed"
) -> list[tuple[int, int]]:
    """Fail the task's next *count* runs; return each one's gap to the next and its statements."""
    clock = FakeClock(task.next_run_at)

    async def fire(_task, lease):
        await lease.finish("failed", error_code=error_code)

    scheduler = PersistentTaskScheduler(
        store,
        fire,
        AsyncMock(),
        now=clock.now,
        busy_until=AsyncMock(return_value=None),
        failure_backoff=failure_backoff,
    )
    polls = []
    for _ in range(count):
        due = store.get(task.id).next_run_at
        clock.advance(due - clock.now())
        with recorded_statements(db_uri) as statements:
            await scheduler.poll_once()
            await _drain(scheduler)
        polls.append((store.get(task.id).next_run_at - due, len(statements)))
    assert [run.status for run in store.list_runs(task.id)[0]] == ["failed"] * count
    return polls


async def test_failing_automations_slow_down_only_while_the_feature_is_on(store, db_uri) -> None:
    # The server checks a trigger every two minutes, so a wait shows in its next check.
    task = _task(store, prompt=_TRIGGER_PROMPT, session_mode="continue")
    # Read at each failure: off, unreadable, on, off again.
    answers = Mock(side_effect=[False, RuntimeError("flag service down"), True, False])
    polls = await _failing_polls(store, db_uri, task, answers, count=4)
    assert [gap for gap, _ in polls] == [120, 120, 5 * 60 + 120, 120]
    # The first poll also does start-up work, so compare the later ones.
    _, unreadable, on, off = (statements for _, statements in polls)
    assert unreadable == off < on


async def test_a_proactive_task_is_never_slowed_or_paused(store, db_uri) -> None:
    from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID

    created = store.create(
        uuid.uuid4().hex, "t", "p", "FREQ=MINUTELY;INTERVAL=10", None, PROACTIVE_AGENT_ID, "UTC"
    )
    polls = await _failing_polls(
        store, db_uri, store.get(created.id), lambda: True, count=8, error_code="host_not_found"
    )
    assert [gap for gap, _ in polls] == [600] * 8
