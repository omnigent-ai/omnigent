"""Event-triggered tasks in :class:`SqlAlchemyScheduledTaskStore`.

Covers the trigger stored as a header line of the prompt, paging the event-triggered
tasks, and recording one pending run per provider event: occurrence-key dedupe, the
per-minute cap, and claims.
"""

from __future__ import annotations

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
