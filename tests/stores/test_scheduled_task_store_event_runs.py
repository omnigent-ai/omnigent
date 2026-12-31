"""Event-triggered tasks in :class:`SqlAlchemyScheduledTaskStore`.

Covers the trigger stored as a header line of the prompt, paging the event-triggered
tasks, and recording one pending run per provider event: occurrence-key dedupe, the
per-minute cap, and claims.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest

from omnigent.entities import ScheduledTask
from omnigent.server.scheduled.schedule import event_trigger_key, occurrence_host_id
from omnigent.server.scheduled.session_triggers import EVENT_TRIGGER_RULE
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

_TRIGGER = {"provider": "omnigent", "events": ["turn.completed"]}


def _uid(seed: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    return store


def _event_task(
    store: SqlAlchemyScheduledTaskStore, seed: str = "event", **kwargs: Any
) -> ScheduledTask:
    kwargs.setdefault("trigger_config", _TRIGGER)
    task = store.create(
        _uid(seed),
        seed,
        "Review the session",
        EVENT_TRIGGER_RULE,
        "alice@example.com",
        _uid("agent"),
        "UTC",
        host_id=_uid("host"),
        **kwargs,
    )
    stored = store.get(task.id)
    assert stored is not None
    return stored


def _record(
    store: SqlAlchemyScheduledTaskStore,
    task: ScheduledTask,
    occurrence: str,
    *,
    now: int = 1_000,
    cap: int = 10,
) -> str:
    key = event_trigger_key("omnigent", occurrence)
    return store.record_event_run(
        task,
        now=now,
        trigger_key=key,
        host_id=occurrence_host_id(task, key),
        max_runs_per_minute=cap,
    )


def _listed(store: SqlAlchemyScheduledTaskStore, provider: str = "omnigent") -> list:
    """Every active task for *provider*, read page by page."""
    tasks, after = store.list_event_triggered_tasks(provider=provider)
    while after is not None:
        page, after = store.list_event_triggered_tasks(provider=provider, after=after)
        tasks.extend(page)
    return tasks


def test_the_trigger_is_stored_as_the_prompts_first_line(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from sqlalchemy import select

    from omnigent.db.db_models import SqlScheduledTask

    task = _event_task(store)
    # Tasks carry the trigger apart from the prompt the agent receives.
    assert (task.prompt, task.trigger_config) == ("Review the session", _TRIGGER)
    with store._session("read_prompt") as session:
        stored = session.scalar(select(SqlScheduledTask.prompt))
    assert stored == (
        '<!-- omnigent-event-trigger v1 {"events":["turn.completed"],"provider":"omnigent"} -->\n'
        "Review the session"
    )
    # A prompt edit keeps the trigger, and removing the trigger keeps the prompt.
    edited = store.update(task.id, prompt="Review it again")
    assert (edited.prompt, edited.trigger_config) == ("Review it again", _TRIGGER)
    cleared = store.update(task.id, trigger_config=None)
    assert (cleared.prompt, cleared.trigger_config) == ("Review it again", None)


def test_an_event_task_keeps_its_rule_and_is_found_by_provider(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    assert (task.rrule, task.trigger_config) == (EVENT_TRIGGER_RULE, _TRIGGER)
    # Its rule is scheduled as usual; the scheduler skips the occurrences.
    assert task.next_run_at is not None
    assert _listed(store) == [task]
    assert _listed(store, "jira") == []
    assert store.update(task.id, state="paused").state == "paused"
    assert _listed(store) == []


def test_switching_between_schedule_and_events(store: SqlAlchemyScheduledTaskStore) -> None:
    scheduled = store.create(_uid("s"), "s", "p", "FREQ=HOURLY", None, _uid("agent"), "UTC")
    assert _listed(store) == []
    evented = store.update(scheduled.id, rrule=EVENT_TRIGGER_RULE, trigger_config=_TRIGGER)
    assert (evented.rrule, evented.trigger_config) == (EVENT_TRIGGER_RULE, _TRIGGER)
    assert _listed(store) == [evented]
    back = store.update(scheduled.id, rrule="FREQ=DAILY", trigger_config=None)
    assert (back.rrule, back.trigger_config) == ("FREQ=DAILY", None)
    assert _listed(store) == []


def test_event_runs_wait_as_pending_runs_and_drop_repeats(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    assert _record(store, task, "s1") == "recorded"
    assert _record(store, task, "s1") == "duplicate"
    assert _record(store, task, "s2") == "recorded"
    pending = sorted(store.list_pending_runs(), key=lambda run: run.trigger_key or "")
    assert [run.trigger_key for run in pending] == [
        event_trigger_key("omnigent", "s1"),
        event_trigger_key("omnigent", "s2"),
    ]
    assert all((run.status, run.lease_expires_at) == ("scheduled", None) for run in pending)
    assert store.claim_pending_run(pending[0], now=1_001, lease_seconds=120) is not None
    # A claimed occurrence still counts as recorded.
    assert _record(store, task, "s1") == "duplicate"


def test_an_oversized_trigger_is_refused(store: SqlAlchemyScheduledTaskStore) -> None:
    with pytest.raises(ValueError, match="exceeds"):
        _event_task(store, "big", trigger_config={"provider": "omnigent", "x": "y" * 13_000})


def test_event_tasks_are_listed_in_id_pages(store: SqlAlchemyScheduledTaskStore) -> None:
    tasks = sorted((_event_task(store, f"page{i}") for i in range(5)), key=lambda t: t.id)
    for index in range(3):
        store.create(
            _uid(f"scheduled{index}"), "s", "p", "FREQ=HOURLY", None, _uid("agent"), "UTC"
        )
    # Each page reads two tasks of any kind, so some pages hold no event task.
    seen, after, pages = [], None, 0
    while True:
        page, after = store.list_event_triggered_tasks(provider="omnigent", after=after, limit=2)
        seen.extend(page)
        pages += 1
        if after is None:
            break
    assert [t.id for t in seen] == [t.id for t in tasks]
    # Eight tasks fill four pages; the empty fifth ends the read.
    assert pages == 5


def test_the_per_minute_cap_drops_events_and_records_one_skip(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    assert [_record(store, task, f"s{i}", cap=2) for i in range(4)] == [
        "recorded",
        "recorded",
        "rate_limited",
        "rate_limited",
    ]
    runs, _ = store.list_runs(task.id)
    skipped = [run for run in runs if run.status == "skipped"]
    assert [(run.error_code, run.trigger_key) for run in skipped] == [
        ("rate_limited", f"rate_limited:{1_000 // 60}")
    ]
    # The window moves on, and the skip itself does not count.
    assert _record(store, task, "later", now=1_061, cap=2) == "recorded"


def test_the_cap_counts_event_runs_and_reads_a_bounded_window(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    # A few Run now requests in the window don't use the event cap.
    for index in range(2):
        store.request_manual_run(task, now=1_000, trigger_key=f"manual:{index}", host_id=None)
    assert [_record(store, task, f"s{i}", cap=2) for i in range(3)] == [
        "recorded",
        "recorded",
        "rate_limited",
    ]
    # The check reads at most twice the cap's runs; that many runs of any kind in a
    # minute is over the cap too.
    other = _event_task(store, "other")
    for index in range(30):
        store.request_manual_run(other, now=1_000, trigger_key=f"manual:{index}", host_id=None)
    assert _record(store, other, "s1", cap=2) == "rate_limited"


def test_a_trigger_changed_since_it_was_listed_is_stale(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    listed = _event_task(store)
    store.update(listed.id, trigger_config={"provider": "omnigent", "events": ["comment.created"]})
    # The worker matched the event against its cached copy: it matches the stored task again.
    assert _record(store, listed, "s1") == "stale"
    assert _record(store, store.get(listed.id), "s1") == "recorded"


def test_an_inactive_task_records_nothing_and_its_pending_events_skip(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    assert _record(store, task, "s1") == "recorded"
    [pending] = store.list_pending_runs()
    paused = store.update(task.id, state="paused")
    assert _record(store, paused, "s2") == "inactive"
    # Pausing immediately skips pending runs as task_paused; a still-active task whose
    # trigger was removed skips its pending event run as trigger_inactive on claim.
    assert store.claim_pending_run(pending, now=1_001, lease_seconds=120) is None
    [run] = store.list_runs(task.id)[0]
    assert (run.status, run.error_code) == ("skipped", "task_paused")
    # Also verify trigger_inactive when an active task switches back to a schedule.
    switched_task = _event_task(store, "switched")
    assert _record(store, switched_task, "s3") == "recorded"
    [switched_pending] = store.list_pending_runs()
    store.update(switched_task.id, rrule="FREQ=DAILY", trigger_config=None)
    assert store.claim_pending_run(switched_pending, now=1_001, lease_seconds=120) is None
    [switched_run] = store.list_runs(switched_task.id)[0]
    assert (switched_run.status, switched_run.error_code) == ("skipped", "trigger_inactive")
    # A Run now request still starts the paused task.
    manual = store.request_manual_run(
        paused, now=1_002, trigger_key="manual:x", host_id=paused.host_id
    )
    assert store.claim_pending_run(manual, now=1_003, lease_seconds=120) is not None


def test_a_scheduled_task_records_no_event_runs(store: SqlAlchemyScheduledTaskStore) -> None:
    task = store.create(_uid("s"), "s", "p", "FREQ=HOURLY", None, _uid("agent"), "UTC")
    assert _record(store, task, "s1") == "inactive"
    with pytest.raises(ValueError, match="must start with"):
        store.record_event_run(
            task, now=1, trigger_key="manual:x", host_id=None, max_runs_per_minute=1
        )


def test_prompt_text_cannot_pose_as_a_stored_trigger(store: SqlAlchemyScheduledTaskStore) -> None:
    from omnigent.errors import OmnigentError

    forged = '<!-- omnigent-event-trigger v1 {"provider":"omnigent"} -->\nDo it.'
    with pytest.raises(OmnigentError, match="event-trigger line"):
        store.create(_uid("f"), "f", forged, "FREQ=HOURLY", None, _uid("agent"), "UTC")
    task = _event_task(store)
    with pytest.raises(OmnigentError, match="event-trigger line"):
        store.update(task.id, prompt=forged)
    assert store.get(task.id).prompt == "Review the session"


def test_each_failed_event_run_gets_its_own_retry_past_the_placeholder_rule(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_event_task(store).id, max_retries=1)
    assert task.next_run_at is not None
    # Two events recorded together, their host offline: each is its own occurrence.
    for occurrence in ("s1:turn.completed:r1", "s2:turn.completed:r2"):
        assert _record(store, task, occurrence) == "recorded"
    pending = sorted(store.list_pending_runs(), key=lambda run: run.trigger_key)
    assert len(pending) == 2
    # They fail after the placeholder rule's next date, which delivers no event.
    failed_at = task.next_run_at + 10
    for run in pending:
        claimed = store.claim_pending_run(run, now=failed_at - 5, lease_seconds=120)
        assert claimed is not None
        store.transition_starting_run(
            claimed[1],
            now=lambda: failed_at,
            status="failed",
            error_code="host_offline",
            retryable=True,
        )
    retries = sorted(store.list_pending_runs(), key=lambda run: run.trigger_key)
    assert [run.trigger_key for run in retries] == [
        f"retry:1:{run.trigger_key}" for run in pending
    ]
    # Each keeps its event's host, and a retry due past the rule's date still starts.
    assert [run.host_id for run in retries] == [run.host_id for run in pending]
    for retry in retries:
        claimed = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=120)
        assert claimed is not None
        assert claimed[1].trigger_key == retry.trigger_key


def test_a_trigger_form_prompt_never_takes_an_event_trigger(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An event header would hide the form's first-line header (a Slack manager's marker
    among them) from servers that don't know event triggers."""
    from omnigent.errors import OmnigentError

    form_prompt = '<!-- omnigent-trigger v1 {"source":"slack"} -->\nWatch the channel.'
    with pytest.raises(OmnigentError, match="trigger form"):
        store.create(
            _uid("form"),
            "form",
            form_prompt,
            EVENT_TRIGGER_RULE,
            "alice@example.com",
            _uid("agent"),
            "UTC",
            host_id=_uid("host"),
            trigger_config=_TRIGGER,
        )
    scheduled = store.create(
        _uid("form-sched"),
        "form-sched",
        form_prompt,
        "FREQ=DAILY",
        "alice@example.com",
        _uid("agent"),
        "UTC",
        host_id=_uid("host"),
    )
    with pytest.raises(OmnigentError, match="trigger form"):
        store.update(scheduled.id, trigger_config=_TRIGGER, rrule=EVENT_TRIGGER_RULE)
    # An event task can't be given a trigger-form prompt either.
    event = _event_task(store, "form-event")
    with pytest.raises(OmnigentError, match="trigger form"):
        store.update(event.id, prompt=form_prompt)
    stored = store.get(scheduled.id)
    assert stored is not None and stored.trigger_config is None
    assert stored.prompt == form_prompt


def _record_batch(
    store: SqlAlchemyScheduledTaskStore,
    task: ScheduledTask,
    occurrences: list[str],
    *,
    now: int = 1_000,
    cap: int = 10,
) -> dict[str, str]:
    """Record several events of *task* in one write; each outcome by occurrence."""
    keys = {event_trigger_key("omnigent", occurrence): occurrence for occurrence in occurrences}
    outcomes = store.record_event_runs(
        task,
        events=[(key, now - len(keys) + index) for index, key in enumerate(keys)],
        now=now,
        max_runs_per_minute=cap,
    )
    return {keys[key]: outcome for key, outcome in outcomes.items()}


def test_a_batch_records_one_run_per_event_and_skips_recorded_ones(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    assert _record(store, task, "s1") == "recorded"
    s1, s2, s3 = (event_trigger_key("omnigent", o) for o in ("s1", "s2", "s3"))
    # The batch repeats s1, and names s2 twice.
    outcomes = store.record_event_runs(
        task,
        events=[(s1, 997), (s2, 998), (s2, 998), (s3, 999)],
        now=1_000,
        max_runs_per_minute=10,
    )
    assert outcomes == {s1: "duplicate", s2: "recorded", s3: "recorded"}
    pending = sorted(store.list_pending_runs(), key=lambda run: run.scheduled_at)
    assert [run.trigger_key for run in pending] == [s2, s3, s1]
    # Each run is dated when its event was matched, and keeps the task's host.
    assert [run.scheduled_at for run in pending] == [998, 999, 1_000]
    assert {run.host_id for run in pending} == {task.host_id}


def test_the_per_minute_cap_counts_a_whole_batch(store: SqlAlchemyScheduledTaskStore) -> None:
    task = _event_task(store)
    assert _record(store, task, "s0", cap=3) == "recorded"
    assert _record_batch(store, task, ["s1", "s2", "s3", "s4"], cap=3) == {
        "s1": "recorded",
        "s2": "recorded",
        "s3": "rate_limited",
        "s4": "rate_limited",
    }
    assert _record_batch(store, task, ["s5"], cap=3) == {"s5": "rate_limited"}
    runs, _ = store.list_runs(task.id)
    # One visible skip for the minute, however many batches were cut.
    assert [run.trigger_key for run in runs if run.status == "skipped"] == [
        f"rate_limited:{1_000 // 60}"
    ]


def test_a_batch_for_a_task_changed_since_it_was_listed_records_nothing(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    listed = _event_task(store)
    store.update(listed.id, trigger_config={"provider": "omnigent", "events": ["comment.created"]})
    assert _record_batch(store, listed, ["s1", "s2"]) == {"s1": "stale", "s2": "stale"}
    paused = store.update(listed.id, state="paused")
    assert _record_batch(store, paused, ["s1"]) == {"s1": "inactive"}
    assert store.list_pending_runs() == []


def test_recording_deletes_finished_event_runs_past_the_newest_ones(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "EVENT_RUN_HISTORY_KEEP", 3)
    monkeypatch.setattr(sqlalchemy_store, "_EVENT_RUN_PRUNE_LIMIT", 2)
    task = _event_task(store)
    # Older history that isn't event runs, as a task that ran on a schedule first has:
    # a Run now request, and a retry of another.
    for index, key in enumerate(("manual:0", "retry:1:manual:1")):
        store.request_manual_run(task, now=900 + index, trigger_key=key, host_id=None)
    assert _record_batch(store, task, [f"old{i}" for i in range(4)]) == {
        f"old{i}": "recorded" for i in range(4)
    }
    with store._session_immediate("finish_runs") as session:
        session.execute(update(SqlScheduledTaskRun).values(status=4, finished_at=1_000))
        session.commit()

    def kept() -> set[str]:
        return {
            (run.trigger_key or "").removeprefix("event:omnigent:")
            for run in store.list_runs(task.id)[0]
        }

    # Each write reads one page of two older than the newest three, carrying on where
    # the last one stopped. Recording old0..old3 read the older history, which stays;
    # the next write deletes the finished event runs after it.
    assert _record_batch(store, task, ["new1"], now=1_100) == {"new1": "recorded"}
    assert kept() == {"manual:0", "retry:1:manual:1", "old2", "old3", "new1"}
    assert _record_batch(store, task, ["new2"], now=1_200) == {"new2": "recorded"}
    assert kept() == {"manual:0", "retry:1:manual:1", "old3", "new1", "new2"}
    # That page reached the end, so the next starts over at the oldest run.
    assert _record_batch(store, task, ["new3"], now=1_300) == {"new3": "recorded"}
    assert kept() == {"manual:0", "retry:1:manual:1", "old3", "new1", "new2", "new3"}
    assert _record_batch(store, task, ["new4"], now=1_400) == {"new4": "recorded"}
    # new1 is still pending, so it stays.
    assert kept() == {"manual:0", "retry:1:manual:1", "new1", "new2", "new3", "new4"}
    # A deleted run frees its key: that event could be recorded again.
    assert _record_batch(store, task, ["old0"], now=1_500) == {"old0": "recorded"}

    # An event whose retry is still to start keeps its first run, which the retry
    # reads its due time from, however much newer history follows.
    _record_batch(store, task, ["waits"], now=1_600)
    waits = event_trigger_key("omnigent", "waits")
    with store._session_immediate("finish_waits") as session:
        session.execute(
            update(SqlScheduledTaskRun)
            .where(SqlScheduledTaskRun.trigger_key == waits)
            .values(status=5, finished_at=1_600, error_code="rate_limited")
        )
        session.commit()
    store.request_manual_run(task, now=1_601, trigger_key=f"retry:1:{waits}", host_id=None)
    for index in range(8):
        _record_batch(store, task, [f"later{index}"], now=1_700 + index)
    assert {"waits", f"retry:1:{waits}"} <= kept()


def _pending_by_occurrence(store: SqlAlchemyScheduledTaskStore) -> dict[str, Any]:
    return {
        (run.trigger_key or "").removeprefix("event:omnigent:"): run
        for run in store.list_pending_runs()
    }


def test_an_event_claim_takes_the_tasks_other_pending_events_for_its_host(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTaskRun

    task = _event_task(store)
    other = _event_task(store, "other")
    _record_batch(store, task, ["s1", "s2", "s3", "s4"])
    _record_batch(store, other, ["o1"])
    pending = _pending_by_occurrence(store)
    # s4 was recorded for another host, such as an earlier sandbox.
    with store._session_immediate("move_host") as session:
        session.execute(
            update(SqlScheduledTaskRun)
            .where(SqlScheduledTaskRun.trigger_key == pending["s4"].trigger_key)
            .values(host_id=_uid("another host"))
        )
        session.commit()

    claimed = store.claim_pending_event_runs(pending["s2"], now=1_001, lease_seconds=120, limit=50)
    assert claimed is not None
    _, leader, followers = claimed
    # The task's other events for its host join it, oldest first, under its lease.
    assert leader.trigger_key == pending["s2"].trigger_key
    assert [run.trigger_key for run in followers] == [pending[o].trigger_key for o in ("s1", "s3")]
    assert all(
        (run.status, run.lease_expires_at) == ("starting", leader.lease_expires_at)
        for run in followers
    )
    # Another task's events and another host's stay pending.
    assert set(_pending_by_occurrence(store)) == {"s4", "o1"}
    # At most *limit* go together.
    _record_batch(store, other, ["o2", "o3"], now=1_010)
    pending = _pending_by_occurrence(store)
    claimed = store.claim_pending_event_runs(pending["o3"], now=1_001, lease_seconds=120, limit=2)
    assert claimed is not None
    assert [run.trigger_key for run in claimed[2]] == [pending["o1"].trigger_key]


def test_runs_claimed_together_share_the_lease_and_the_outcome(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    _record_batch(store, task, ["s1", "s2", "s3"])
    pending = _pending_by_occurrence(store)
    claimed = store.claim_pending_event_runs(pending["s1"], now=1_001, lease_seconds=120, limit=50)
    assert claimed is not None
    _, leader, followers = claimed
    ids = [run.id for run in followers]
    renewed = store.renew_starting_run(
        leader.id, now=lambda: 1_050, lease_seconds=120, dispatching=True, followers=ids
    )
    assert renewed is not None and renewed.lease_expires_at == 1_170
    conversation = _uid("conversation")
    attached = store.transition_starting_run(
        renewed, now=lambda: 1_060, status="starting", conversation_id=conversation, followers=ids
    )
    assert attached is not None
    # The prompt started a session: it tracks the leader alone, and the rest are delivered.
    store.transition_starting_run(
        attached, now=lambda: 1_070, status="running", conversation_id=conversation, followers=ids
    )
    runs = {run.id: run for run in store.list_runs(task.id)[0]}
    assert runs[leader.id].status == "running"
    assert [(runs[i].status, runs[i].conversation_id, runs[i].lease_expires_at) for i in ids] == [
        ("succeeded", conversation, None)
    ] * 2


def test_a_retryable_failure_returns_the_others_to_wait_for_the_retry(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled.schedule import RATE_LIMITED_STARTUP_ERROR_CODE
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    task = store.update(_event_task(store).id, max_retries=1)
    _record_batch(store, task, ["s1", "s2", "s3"])
    pending = _pending_by_occurrence(store)
    claimed = store.claim_pending_event_runs(pending["s1"], now=1_001, lease_seconds=120, limit=50)
    assert claimed is not None
    _, leader, followers = claimed
    store.transition_starting_run(
        leader,
        now=lambda: 1_010,
        status="failed",
        error_code="host_offline",
        retryable=True,
        followers=[run.id for run in followers],
    )
    # One retry, for the run that led; the others are pending again, unclaimed.
    waiting = _pending_by_occurrence(store)
    retry_key = f"retry:1:{leader.trigger_key}"
    assert set(waiting) == {"s2", "s3", retry_key}
    assert all(waiting[o].lease_expires_at is None for o in ("s2", "s3"))
    # They wait for the retry, which delivers them.
    assert (
        store.claim_pending_event_runs(waiting["s2"], now=1_011, lease_seconds=120, limit=50)
        is None
    )
    claimed = store.claim_pending_event_runs(
        waiting[retry_key], now=1_011, lease_seconds=120, limit=50
    )
    assert claimed is not None
    assert sorted(run.trigger_key for run in claimed[2]) == sorted(
        waiting[o].trigger_key for o in ("s2", "s3")
    )

    # The retry is rate-limited: its next start is deferred, and they wait for it again.
    store.transition_starting_run(
        claimed[1],
        now=lambda: 1_020,
        status="failed",
        error_code=RATE_LIMITED_STARTUP_ERROR_CODE,
        retryable=True,
        followers=[run.id for run in claimed[2]],
    )
    deferred = _pending_by_occurrence(store)[f"retry:2:{leader.trigger_key}"]
    assert deferred.scheduled_at > 1_020
    # Many newer events arrive meanwhile, and history is pruned past the newest one.
    monkeypatch.setattr(sqlalchemy_store, "EVENT_RUN_HISTORY_KEEP", 1)
    for index in range(4):
        _record_batch(store, task, [f"later{index}"], now=1_030 + index)
    # The tries the deferred retry counts, and the first run its due time comes from, stay.
    keys = {run.trigger_key for run in store.list_runs(task.id)[0]}
    assert {leader.trigger_key, retry_key} <= keys
    # So when it is limited again, it still gets the next deferred start.
    again = store.claim_pending_event_runs(
        deferred, now=deferred.scheduled_at, lease_seconds=120, limit=50
    )
    assert again is not None
    store.transition_starting_run(
        again[1],
        now=lambda: deferred.scheduled_at + 1,
        status="failed",
        error_code=RATE_LIMITED_STARTUP_ERROR_CODE,
        retryable=True,
        followers=[run.id for run in again[2]],
    )
    assert f"retry:3:{leader.trigger_key}" in _pending_by_occurrence(store)

    # A task moved to another host: retries due later still name the old one, ahead of
    # one for the new host. A first try for the new host still waits for that one.
    moved = store.update(_event_task(store, "moved").id, max_retries=1)
    old_host = _uid("old host")
    for index in range(20):
        old_event = event_trigger_key("omnigent", f"before-move-{index}")
        store.request_manual_run(
            moved, now=5_000 + index, trigger_key=f"retry:1:{old_event}", host_id=old_host
        )
    new_event = event_trigger_key("omnigent", "after-move")
    store.request_manual_run(
        moved, now=5_100, trigger_key=f"retry:1:{new_event}", host_id=moved.host_id
    )
    _record_batch(store, moved, ["first-try"], now=2_000, cap=60)
    first_try = _pending_by_occurrence(store)["first-try"]
    assert (
        store.claim_pending_event_runs(first_try, now=2_001, lease_seconds=120, limit=50) is None
    )
    assert "first-try" in _pending_by_occurrence(store)


def test_pruning_reads_seek_the_index_on_a_long_history(
    store: SqlAlchemyScheduledTaskStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlalchemy as sa
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    if not db_uri.startswith("sqlite"):
        pytest.skip("reads SQLite's query plans")
    monkeypatch.setattr(sqlalchemy_store, "EVENT_RUN_HISTORY_KEEP", 10)
    task = _event_task(store)
    # A long finished history for one task, with the statistics ANALYZE gives the planner.
    for start in range(0, 3_000, 500):
        _record_batch(store, task, [f"old{i}" for i in range(start, start + 500)], cap=10_000)
    with store._session_immediate("finish_runs") as session:
        session.execute(update(SqlScheduledTaskRun).values(status=4, finished_at=1_000))
        session.commit()
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.exec_driver_sql("ANALYZE")

    executed: list[tuple[str, object]] = []

    def record(_conn, _cursor, statement, parameters, *_args) -> None:
        executed.append((statement, parameters))

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        _record_batch(store, task, ["new"], now=2_000, cap=10_000)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    reads = [
        (statement, parameters)
        for statement, parameters in executed
        if statement.lstrip().upper().startswith("SELECT") and "scheduled_task_runs" in statement
    ]
    # Pruning ran: it read the unfinished retries its page has to keep.
    assert any("trigger_kind" in statement for statement, _ in reads)
    with engine.connect() as connection:
        for statement, parameters in reads:
            plan = " ".join(
                str(row[-1])
                for row in connection.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN {statement}", parameters
                )
            )
            assert not re.search(r"SCAN scheduled_task_runs(?! USING)", plan), (statement, plan)


def test_a_run_now_retry_leaves_the_tasks_events_claimable(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _event_task(store)
    # A Run now that failed and waits for its retry on the task's host.
    store.request_manual_run(task, now=1_000, trigger_key="retry:1:manual:1", host_id=task.host_id)
    _record_batch(store, task, ["s1"], now=1_001)

    # That retry can't take the event along, so the event is claimed now.
    claimed = store.claim_pending_event_runs(
        _pending_by_occurrence(store)["s1"], now=1_002, lease_seconds=120, limit=50
    )
    assert claimed is not None


def test_a_retryable_failure_without_a_retry_left_fails_the_whole_group(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_event_task(store).id, max_retries=0)
    _record_batch(store, task, ["s1", "s2"])
    pending = _pending_by_occurrence(store)
    claimed = store.claim_pending_event_runs(pending["s1"], now=1_001, lease_seconds=120, limit=50)
    assert claimed is not None
    _, leader, followers = claimed
    store.transition_starting_run(
        leader,
        now=lambda: 1_010,
        status="failed",
        error_code="host_offline",
        retryable=True,
        followers=[run.id for run in followers],
    )
    # No retry was recorded, so nothing waits: the event that joined fails with it.
    assert store.list_pending_runs() == []
    runs = {run.trigger_key: run for run in store.list_runs(task.id)[0]}
    assert [
        (runs[pending[o].trigger_key].status, runs[pending[o].trigger_key].error_code)
        for o in ("s1", "s2")
    ] == [("failed", "host_offline")] * 2


def test_events_that_each_get_a_fresh_sandbox_are_claimed_alone(
    store: SqlAlchemyScheduledTaskStore, db_uri: str
) -> None:
    from tests._helpers.statements import recorded_statements

    created = store.create(
        _uid("sandboxed"),
        "sandboxed",
        "Review the session",
        EVENT_TRIGGER_RULE,
        "alice@example.com",
        _uid("agent"),
        "UTC",
        execution_target="managed_sandbox",
        trigger_config=_TRIGGER,
    )
    task = store.get(created.id)
    assert task is not None
    _record_batch(store, task, ["s1", "s2"])
    pending = _pending_by_occurrence(store)
    # Each event has its own sandbox, so none can join another's.
    assert pending["s1"].host_id != pending["s2"].host_id
    with recorded_statements(db_uri) as statements:
        claimed = store.claim_pending_event_runs(
            pending["s1"], now=1_001, lease_seconds=120, limit=50
        )
    assert claimed is not None and claimed[2] == []
    # Neither the task's waiting retries nor its other pending runs were read, and the
    # task was read once, as the claim locked it.
    assert not [sql for sql in statements if "trigger_kind" in sql.split("WHERE", 1)[-1]]
    task_reads = [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and re.search(r"FROM scheduled_tasks\b", sql)
    ]
    assert len(task_reads) == 1, task_reads


def test_webhook_keys_survive_history_cleanup_and_throttling(
    store: SqlAlchemyScheduledTaskStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled.webhooks import key_for_delivery
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "EVENT_RUN_HISTORY_KEEP", 1)
    session = _uid("original")
    task = store.create(
        _uid("webhook"),
        "watch",
        "check",
        EVENT_TRIGGER_RULE,
        "alice@example.com",
        _uid("agent"),
        "UTC",
        session_mode="continue",
        session_id=session,
        trigger_config={"provider": "webhook"},
    )
    hook = task.webhook_id
    assert hook is not None

    def record(at: int, key: str, state: str = "failed") -> str:
        return store.record_event_run(
            task,
            now=at,
            trigger_key=key_for_delivery(hook, session, key),
            host_id=None,
            max_runs_per_minute=1,
            event_payload={"state": state},
        )

    assert record(1000, "one") == "recorded"
    [pending] = store.list_pending_runs()
    claimed = store.claim_pending_run(pending, now=1001, lease_seconds=120)
    assert claimed is not None
    store.transition_starting_run(
        claimed[1], now=lambda: 1002, status="succeeded", conversation_id=session
    )
    assert record(1003, "two") == "rate_limited"
    assert record(1003, "one") == "duplicate"
    assert record(1003, "one", "ok") == "conflict"
    assert record(1061, "two") == "recorded"
    assert record(1122, "three") == "recorded"
    store = SqlAlchemyScheduledTaskStore(db_uri)
    assert record(1000 + 86400, "one") == "duplicate"
    assert record(1001 + 86400, "four") == "recorded"
    assert record(1100 + 86400, "one") == "recorded"
