"""Tests for :mod:`omnigent.server.scheduled.idle_archive`.

Real SQLite stores back every row: the sweep's decisions run against the same
label, live-state and updated_at persistence the server reads. Only time is
frozen — sessions are created at a fixed epoch and each sweep runs at a chosen
later one.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable

import pytest

from omnigent.db.db_models import SqlConversation, SqlConversationLabel, workspace_scope
from omnigent.entities import Conversation
from omnigent.server.scheduled.idle_archive import (
    AutomationIdleArchiver,
    sweep_interval_seconds,
)
from omnigent.stores.conversation_store import (
    CONTINUED_BY_AUTOMATION_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    family_pinned_label_key,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
    SqlAlchemyScheduledTaskStore,
)
from tests._helpers.statements import recorded_statements

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("frozen_recurrence_clock")]

_T0 = 2_000_000_000
_WINDOW = 3600
_SWEEP_AT = _T0 + _WINDOW + 5  # Every untouched session is idle by this clock.


def _uid(seed: str) -> str:
    """Deterministic bare 32-char hex UUID, the stored shape of task and agent ids."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex


@pytest.fixture()
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture()
def tasks(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    return SqlAlchemyScheduledTaskStore(db_uri)


@pytest.fixture(autouse=True)
def _frozen_creation_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sessions are born at ``_T0`` so idle age is a chosen sweep clock."""
    import omnigent.stores.conversation_store.sqlalchemy_store as store_mod

    monkeypatch.setattr(store_mod, "now_epoch", lambda: _T0)


def _automation_session(conversations: SqlAlchemyConversationStore, origin: str) -> Conversation:
    """A session a firing created: the initial-run label a fork does not carry."""
    return conversations.create_conversation(labels={SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: origin})


def _child_of(conversations: SqlAlchemyConversationStore, creator: Conversation) -> Conversation:
    return conversations.create_conversation(labels={CREATED_BY_SESSION_LABEL_KEY: creator.id})


def _continued_task(
    conversations: SqlAlchemyConversationStore,
    target: Conversation,
    *,
    workspace: int = 0,
) -> None:
    """A continue task saved onto *target*, marking it as the save path does.

    The task row itself does not matter to the sweep; the marker the save
    stamps under the session's lock is what protects the session.
    """
    if workspace:
        with workspace_scope(workspace):
            marked = conversations.note_continuation_target(target.id, target)
    else:
        marked = conversations.note_continuation_target(target.id, target)
    assert marked is True


def _archiver(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
    *,
    now: int = _SWEEP_AT,
    idle_seconds: int = _WINDOW,
    enabled: Callable[[], bool] | None = None,
    session_page_size: int = 200,
) -> AutomationIdleArchiver:
    # The app wires a live gate when it wires retention; the tests wire one too.
    conversations.idle_archive_gate = lambda: True
    return AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=idle_seconds,
        sweep_interval_s=30,
        enabled=enabled or (lambda: True),
        clock=lambda: now,
        session_page_size=session_page_size,
    )


def _is_archived(
    conversations: SqlAlchemyConversationStore, conv: Conversation, *, workspace: int = 0
) -> bool:
    if workspace:
        with workspace_scope(workspace):
            fetched = conversations.get_conversation(conv.id)
    else:
        fetched = conversations.get_conversation(conv.id)
    assert fetched is not None
    return fetched.archived


def _bump_updated_at(
    conversations: SqlAlchemyConversationStore, conv: Conversation, to: int
) -> None:
    with conversations._conv_session("test_setup") as session:
        row = session.get(SqlConversation, (0, conv.id))
        assert row is not None
        row.updated_at = to


def _set_label(
    conversations: SqlAlchemyConversationStore,
    conv: Conversation,
    key: str,
    value: str,
) -> None:
    """Write any label row directly; family pins are server-owned on the public path."""
    with conversations._conv_session("test_setup") as session:
        session.merge(
            SqlConversationLabel(
                workspace_id=0, conversation_id=conv.id, key=key, value=value, updated_at=_T0
            )
        )


# ── the archive rule ─────────────────────────────────────────────────────────


async def test_archives_idle_automation_sessions_and_their_created_children(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """An automation firing's session and its created-session family are archived."""
    automation = _automation_session(conversations, "task-1")
    child = _child_of(conversations, automation)
    grandchild = _child_of(conversations, child)
    interactive = conversations.create_conversation(title="a person's own chat")
    interactive_child = _child_of(conversations, interactive)

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 3
    assert _is_archived(conversations, automation)
    assert _is_archived(conversations, child)
    assert _is_archived(conversations, grandchild)
    assert not _is_archived(conversations, interactive)
    assert not _is_archived(conversations, interactive_child)


async def test_archives_per_workspace_and_keeps_continued_targets(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A continued session is kept in its own workspace; other workspaces still sweep."""
    # Retention runs from the start, as a wired server does, so the saves mark.
    conversations.idle_archive_gate = lambda: True
    continued = _automation_session(conversations, "task-1")
    _continued_task(conversations, continued)
    free = _automation_session(conversations, "task-2")
    with workspace_scope(7):
        tenant_continued = _automation_session(conversations, "task-3")
        tenant_free = _automation_session(conversations, "task-4")
    _continued_task(conversations, tenant_continued, workspace=7)

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 2
    assert not _is_archived(conversations, continued)
    assert _is_archived(conversations, free)
    assert not _is_archived(conversations, tenant_continued, workspace=7)
    assert _is_archived(conversations, tenant_free, workspace=7)


async def test_keeps_pinned_sessions_and_never_removes_a_pin(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A pin by any user keeps the session, and the sweep never clears pins."""
    owner_key = pinned_label_key("owner@example.test")
    family_key = family_pinned_label_key("owner@example.test")
    pinned = _automation_session(conversations, "task-1")
    _set_label(conversations, pinned, owner_key, "1700000000000")
    parent = _automation_session(conversations, "task-2")
    family_pinned_child = _child_of(conversations, parent)
    _set_label(conversations, family_pinned_child, family_key, "1700000000000")
    plain_child = _child_of(conversations, parent)
    plain_automation = _automation_session(conversations, "task-3")

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 3
    assert not _is_archived(conversations, pinned)
    assert not _is_archived(conversations, family_pinned_child)
    assert _is_archived(conversations, parent)
    assert _is_archived(conversations, plain_child)
    assert _is_archived(conversations, plain_automation)
    assert owner_key in conversations.get_conversation(pinned.id).labels


async def test_keeps_busy_sessions_and_their_descendants(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A busy session is kept, and so is everything created below it."""
    running = _automation_session(conversations, "task-1")
    conversations.set_session_live_status(running.id, "running")
    running_child = _child_of(conversations, running)

    waiting = _automation_session(conversations, "task-2")
    conversations.set_session_live_status(waiting.id, "waiting")
    elicitation = _automation_session(conversations, "task-3")
    conversations.set_pending_elicitation_count(elicitation.id, 1)
    background = _automation_session(conversations, "task-4")
    conversations.set_background_work_running(background.id, True)
    idle = _automation_session(conversations, "task-5")

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 1
    assert not _is_archived(conversations, running)
    assert not _is_archived(conversations, running_child)
    assert not _is_archived(conversations, waiting)
    assert not _is_archived(conversations, elicitation)
    assert not _is_archived(conversations, background)
    assert _is_archived(conversations, idle)


async def test_keeps_sessions_active_inside_the_window(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A session whose last activity is newer than the window is kept."""
    active = _automation_session(conversations, "task-1")
    _bump_updated_at(conversations, active, _SWEEP_AT - 10)
    idle = _automation_session(conversations, "task-2")

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 1
    assert not _is_archived(conversations, active)
    assert _is_archived(conversations, idle)


async def test_keeps_a_session_that_resumed_after_the_scan(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """The conditional archive rechecks the row, so a post-scan resume keeps the session.

    Takes a real scan page while the session is idle, resumes it, then sweeps
    that stale page: the decision passes on the snapshot, and the store write
    must refuse under its locks.
    """
    resumed = _automation_session(conversations, "task-1")
    page = conversations.scan_sessions_page(limit=100)
    conversations.set_session_live_status(resumed.id, "running")

    archived = await _archiver(conversations, tasks).sweep_page(
        page, idle_before=_SWEEP_AT - _WINDOW
    )

    assert archived == 0
    assert not _is_archived(conversations, resumed)


async def test_keeps_a_session_pinned_after_the_scan(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A pin that lands after the scan page is still honoured by the archive write."""
    automation = _automation_session(conversations, "task-1")
    page = conversations.scan_sessions_page(limit=100)
    pin_key = pinned_label_key("owner@example.test")
    _set_label(conversations, automation, pin_key, "1700000000000")

    archived = await _archiver(conversations, tasks).sweep_page(
        page, idle_before=_SWEEP_AT - _WINDOW
    )

    assert archived == 0
    assert not _is_archived(conversations, automation)
    assert pin_key in conversations.get_conversation(automation.id).labels


async def test_keeps_a_child_whose_creator_resumed_after_the_scan(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A creator that resumes after the scan keeps its descendants.

    Both pass the decision on the stale page; the creator's own write refuses,
    and the child's write must refuse too because it re-checks the creator
    under the same locks instead of only its own row.
    """
    automation = _automation_session(conversations, "task-1")
    child = _child_of(conversations, automation)
    grandchild = _child_of(conversations, child)
    page = conversations.scan_sessions_page(limit=100)
    archiver = _archiver(conversations, tasks)

    # The creator resumes after the sweep hydrated its state: the stale
    # decision still clears, and the locked revalidation in each write must
    # refuse the creator, the child and the grandchild.
    original = archiver._select_archivable

    def resume_then_select(candidates, *, idle_before, fetched):
        conversations.set_session_live_status(automation.id, "running")
        return original(candidates, idle_before=idle_before, fetched=fetched)

    archiver._select_archivable = resume_then_select  # type: ignore[method-assign]

    archived = await archiver.sweep_page(page, idle_before=_SWEEP_AT - _WINDOW)

    assert archived == 0
    assert not _is_archived(conversations, automation)
    assert not _is_archived(conversations, child)
    assert not _is_archived(conversations, grandchild)


async def test_a_continuation_target_saved_after_the_scan_is_kept(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task saved onto a session after the sweep's snapshot keeps it, with descendants.

    The save stamps the continued-by-automation marker under the session's
    conversation lock — what the task-save path does — and the archive's
    locked marker re-read refuses both the session and the child whose write
    re-checks its chain.
    """
    automation = _automation_session(conversations, "task-1")
    child = _child_of(conversations, automation)
    archiver = _archiver(conversations, tasks)  # Wires the store's locks.
    page = conversations.scan_sessions_page(limit=100)
    # The task save, after the sweep took its snapshot.
    observed = conversations.get_conversation(automation.id)
    assert conversations.note_continuation_target(automation.id, observed) is True

    archived = await archiver.sweep_page(page, idle_before=_SWEEP_AT - _WINDOW)

    assert archived == 0
    assert not _is_archived(conversations, automation)
    assert not _is_archived(conversations, child)


async def test_an_existing_target_at_enablement_is_kept_after_the_backfill(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
) -> None:
    """A target saved before retention ran is marked by the enablement backfill.

    The backfill pages the whole task table in bounded batches before the
    first sweep, so a pre-enablement continue target — with no marker, since
    its save ran with coordination off — is kept once retention starts.
    """
    from omnigent.db.db_models import SqlConversation

    target = _automation_session(conversations, "task-1")
    untargeted = _automation_session(conversations, "task-2")
    # The save predates retention: no marker, and the task row points at it.
    tasks.create(
        scheduled_task_id=_uid("pre-enable"),
        name="continue the run",
        prompt="p",
        rrule="FREQ=DAILY",
        user_id=None,
        agent_id=_uid("agent"),
        timezone="UTC",
        session_mode="continue",
        session_id=target.id,
    )
    assert (
        CONTINUED_BY_AUTOMATION_LABEL_KEY not in conversations.get_conversation(target.id).labels
    )
    # An idle session the backfill must not touch beyond the scan's pages.
    with conversations._conv_session("test_setup") as setup:
        setup.get(SqlConversation, (0, target.id)).updated_at = 1
        setup.get(SqlConversation, (0, untargeted.id)).updated_at = 1

    archiver = _archiver(conversations, tasks)
    clock = {"now": _SWEEP_AT}
    archiver._clock = lambda: clock["now"]  # type: ignore[method-assign]
    await archiver.poll_due()  # Spawns the backfill.
    assert archiver._backfill_task is not None
    await asyncio.wait_for(archiver._backfill_task, 10)
    assert archiver._backfill_done is True
    assert CONTINUED_BY_AUTOMATION_LABEL_KEY in conversations.get_conversation(target.id).labels

    await archiver.poll_due()  # Arms the interval.
    clock["now"] += 31
    await archiver.poll_due()
    sweep = archiver._sweep_task
    assert sweep is not None
    await asyncio.wait_for(sweep, 10)

    assert not _is_archived(conversations, target)
    assert _is_archived(conversations, untargeted)


async def test_a_stale_backfill_does_not_set_done_after_a_mid_run_closed_window(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backfill that misses a closed-gate window abandons its run.

    The run sits between pages when the gate closes and reopens, so it never
    sees the closed gate. Without the generation check it would finish its
    remaining pages and set done, hiding a save made during the window on a
    page it had already passed. The stale run must exit without touching
    done, and the fresh run the reopen spawns marks the missed target.
    """
    import omnigent.server.scheduled.idle_archive as archive_module
    from omnigent.db.db_models import SqlConversation

    def create_continue_task(task_id: str, session: Conversation) -> None:
        tasks.create(
            scheduled_task_id=task_id,
            name="continue the run",
            prompt="p",
            rrule="FREQ=DAILY",
            user_id=None,
            agent_id=_uid("agent"),
            timezone="UTC",
            session_mode="continue",
            session_id=session.id,
        )

    def backdate(session: Conversation) -> Conversation:
        with conversations._conv_session("test_setup") as setup:
            row = setup.get(SqlConversation, (0, session.id))
            assert row is not None
            row.updated_at = 1
        fetched = conversations.get_conversation(session.id)
        assert fetched is not None
        return fetched

    # Page one holds the mid-id task; the backfill stalls fetching page two.
    mid_session = backdate(_automation_session(conversations, "task-1"))
    late_session = backdate(_automation_session(conversations, "task-2"))
    create_continue_task("80" + "0" * 30, mid_session)
    create_continue_task("ff" + "0" * 30, late_session)
    monkeypatch.setattr(archive_module, "_BACKFILL_PAGE_SIZE", 1)

    # The scan runs on a worker thread; threading events pace it against the
    # event loop, and the awaits below wrap loop-side futures.
    page_one_returned = threading.Event()
    release_stuck_fetch = threading.Event()
    real_scan = tasks.scan_tasks_page
    calls = {"count": 0}

    def paced_scan(**kwargs: object) -> list[tuple[int, str, str | None, str]]:
        calls["count"] += 1
        page = real_scan(**kwargs)  # type: ignore[arg-type]
        if calls["count"] == 1:
            page_one_returned.set()
            release_stuck_fetch.wait(10)
        return page

    monkeypatch.setattr(tasks, "scan_tasks_page", paced_scan)

    gate = {"open": False}
    conversations.idle_archive_gate = lambda: gate["open"]
    clock = {"now": _SWEEP_AT}
    archiver = AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=_WINDOW,
        sweep_interval_s=30,
        enabled=lambda: gate["open"],
        clock=lambda: clock["now"],
    )

    # Enable: the backfill finishes page one and stalls inside the second
    # fetch. The closed gate resets the state and bumps the generation.
    gate["open"] = True
    await archiver.poll_due()
    stale = archiver._backfill_task
    assert stale is not None
    await asyncio.to_thread(page_one_returned.wait, 10)
    gate["open"] = False
    await archiver.poll_due()
    assert archiver._backfill_done is False
    assert archiver._backfill_cursor is None

    # A continue task saved during the window, sorting before the passed
    # page: the stale run resumes past it, so only a fresh full run marks it.
    missed_session = backdate(_automation_session(conversations, "task-3"))
    create_continue_task("00" + "0" * 30, missed_session)

    # The stale run finishes its remaining page and must not set done.
    release_stuck_fetch.set()
    await asyncio.wait_for(stale, 10)
    assert archiver._backfill_done is False

    # Reopen: a fresh backfill marks everything, including the missed target.
    gate["open"] = True
    await archiver.poll_due()
    fresh = archiver._backfill_task
    assert fresh is not None and fresh is not stale
    await asyncio.wait_for(fresh, 10)
    assert archiver._backfill_done is True
    for session in (mid_session, late_session, missed_session):
        assert (
            CONTINUED_BY_AUTOMATION_LABEL_KEY in conversations.get_conversation(session.id).labels
        )

    # The sweep that follows keeps every target and takes the untargeted peer.
    untargeted = backdate(_automation_session(conversations, "task-4"))
    await archiver.poll_due()
    clock["now"] += 31
    await archiver.poll_due()
    await asyncio.wait_for(archiver._sweep_task, 10)
    for session in (mid_session, late_session, missed_session):
        assert not _is_archived(conversations, session)
    assert _is_archived(conversations, untargeted)


async def test_a_task_saved_while_the_gate_was_closed_is_marked_on_reenable(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
) -> None:
    """A save during a closed-gate window is caught by the next enablement backfill.

    The backfill's done state is process-local and the save skipped marking,
    so observing the closed gate resets it: off → on → off → on re-backfills
    before any sweep, and the target saved in the second off window is kept.
    """
    from omnigent.db.db_models import SqlConversation

    def backdate(conv: Conversation) -> None:
        with conversations._conv_session("test_setup") as setup:
            row = setup.get(SqlConversation, (0, conv.id))
            assert row is not None
            row.updated_at = 1

    gate = {"open": False}
    # One store gate drives both the archiver and the save-path coordination,
    # as the server's single feature flag does.
    conversations.idle_archive_gate = lambda: gate["open"]
    clock = {"now": _SWEEP_AT}
    archiver = AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=_WINDOW,
        sweep_interval_s=30,
        enabled=lambda: gate["open"],
        clock=lambda: clock["now"],
    )

    # Enable: backfill, arm, sweep. Nothing to protect yet.
    gate["open"] = True
    await archiver.poll_due()
    await asyncio.wait_for(archiver._backfill_task, 10)
    await archiver.poll_due()
    clock["now"] += 31
    await archiver.poll_due()
    await asyncio.wait_for(archiver._sweep_task, 10)

    # Disable: the next poll observes the closed gate and resets the backfill.
    gate["open"] = False
    await archiver.poll_due()
    assert archiver._backfill_done is False
    assert archiver._backfill_cursor is None

    # A continue task saved while the gate is closed: no marker is written.
    saved_while_closed = _automation_session(conversations, "task-1")
    backdate(saved_while_closed)
    tasks.create(
        scheduled_task_id=_uid("closed-window"),
        name="continue the run",
        prompt="p",
        rrule="FREQ=DAILY",
        user_id=None,
        agent_id=_uid("agent"),
        timezone="UTC",
        session_mode="continue",
        session_id=saved_while_closed.id,
    )
    assert (
        CONTINUED_BY_AUTOMATION_LABEL_KEY
        not in conversations.get_conversation(saved_while_closed.id).labels
    )

    # Enable again: the backfill re-runs before any sweep and marks it.
    gate["open"] = True
    await archiver.poll_due()
    assert archiver._backfill_task is not None
    await asyncio.wait_for(archiver._backfill_task, 10)
    assert (
        CONTINUED_BY_AUTOMATION_LABEL_KEY
        in conversations.get_conversation(saved_while_closed.id).labels
    )

    # The sweep that follows keeps the target; an untargeted idle peer goes.
    # The first phase's sweep re-armed at its own time plus up to
    # int(interval * 1.1) = 33s, so the clock must advance past that leftover
    # armed time — 31s would leave the sweep unspawned whenever the jittered
    # re-arm exceeded it, and the peer stayed unarchived.
    untargeted = _automation_session(conversations, "task-2")
    backdate(untargeted)
    clock["now"] += 40
    await archiver.poll_due()
    await asyncio.wait_for(archiver._sweep_task, 10)

    assert not _is_archived(conversations, saved_while_closed)
    assert _is_archived(conversations, untargeted)


async def test_a_first_adopted_session_is_kept(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
) -> None:
    """The session a continue task's first firing adopts is marked at adoption.

    A schedule whose interval outlives the idle window would otherwise let the
    sweep take the adopted session before its second run.
    """
    from omnigent.server.scheduled.fire import FireDeps, _mark_continued

    adopted = _automation_session(conversations, "task-1")
    # Retention runs, as it does when the adopting firing happens.
    conversations.idle_archive_gate = lambda: True
    deps = FireDeps(
        scheduled_task_store=tasks,
        agent_store=None,
        conversation_store=conversations,
        permission_store=None,
        policy_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=None,
        runner_router=None,
        tunnel_registry=None,
        file_store=None,
        artifact_store=None,
        sandbox_config=None,
        managed_launches=None,
        startup_inputs=None,
        app_state=None,
        project_store=None,
        single_user_owner=None,
        host_reconnect_grace_s=180,
    )

    assert await _mark_continued(deps, adopted) is True

    assert CONTINUED_BY_AUTOMATION_LABEL_KEY in conversations.get_conversation(adopted.id).labels
    archived = await _archiver(conversations, tasks).sweep_once()
    assert archived == 0
    assert not _is_archived(conversations, adopted)


async def test_a_firing_marks_its_continued_session(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
) -> None:
    """A continue-mode firing stamps the marker, in the same locked write.

    Also the fallback for tasks saved before retention was enabled: their
    targets are marked at the next firing. While retention is off, the same
    firing adds no statements for the marker.
    """
    from tests._helpers.statements import recorded_statements

    continued = _automation_session(conversations, "task-1")

    run_id = _uid("run")
    without_marker = conversations.update_scheduled_run_label
    baseline_statements = None
    with recorded_statements(engines=[conversations._conv_engine]) as disabled:
        conversations.update_scheduled_run_label = without_marker
        conversations.update_scheduled_run_label(
            continued.id, run_id, action="begin", note_continuation=True
        )
        baseline_statements = list(disabled)
    del baseline_statements
    assert (
        CONTINUED_BY_AUTOMATION_LABEL_KEY
        not in conversations.get_conversation(continued.id).labels
    )

    # The enabled write differs only by the marker: one extra label statement.
    conversations.idle_archive_gate = lambda: True
    with recorded_statements(engines=[conversations._conv_engine]) as enabled_statements:
        conversations.update_scheduled_run_label(
            continued.id, run_id, action="begin", note_continuation=True
        )
    assert CONTINUED_BY_AUTOMATION_LABEL_KEY in conversations.get_conversation(continued.id).labels
    del enabled_statements

    conversations.idle_archive_gate = lambda: True
    conversations.update_scheduled_run_label(
        continued.id, run_id, action="begin", note_continuation=True
    )
    assert CONTINUED_BY_AUTOMATION_LABEL_KEY in conversations.get_conversation(continued.id).labels


async def test_a_marked_session_and_its_descendants_are_kept(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
) -> None:
    """A session any automation has ever continued stays, and so does everything below it."""
    marked = _automation_session(conversations, "task-1")
    child = _child_of(conversations, marked)
    grandchild = _child_of(conversations, child)
    _set_label(conversations, marked, CONTINUED_BY_AUTOMATION_LABEL_KEY, "1")
    unmarked = _automation_session(conversations, "task-2")

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 1
    assert not _is_archived(conversations, marked)
    assert not _is_archived(conversations, child)
    assert not _is_archived(conversations, grandchild)
    assert _is_archived(conversations, unmarked)


async def test_a_continuation_save_refuses_an_archived_session(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A task cannot be saved onto a session the archive already archived."""
    from omnigent.errors import ErrorCode, OmnigentError

    automation = _automation_session(conversations, "task-1")
    await _archiver(conversations, tasks).sweep_once()
    assert _is_archived(conversations, automation)
    observed = conversations.get_conversation(automation.id)

    with pytest.raises(OmnigentError, match="archived") as raised:
        conversations.note_continuation_target(automation.id, observed)

    assert raised.value.code == ErrorCode.INVALID_INPUT


async def test_a_continuation_refresh_returns_only_existence(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """The refresh writes only the activity stamp; the caller keeps its session.

    The task-save path reads the continued session once, labels and live state
    included; the refresh must not replace that read with a bare row.
    """
    automation = _automation_session(conversations, "task-1")
    conversations.idle_archive_gate = lambda: True
    observed = conversations.get_conversation(automation.id)

    assert conversations.note_continuation_target(automation.id, observed) is True
    # A missing session reports not-found rather than raising, so the save
    # maps it to its own 404.
    assert conversations.note_continuation_target("ab" * 16, None) is False


async def test_continuation_refresh_is_a_passthrough_while_retention_is_off(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """With retention disabled, the save's refresh adds no statements at all."""
    from tests._helpers.statements import recorded_statements

    automation = _automation_session(conversations, "task-1")
    observed = conversations.get_conversation(automation.id)
    assert conversations.idle_archive_gate is None

    with recorded_statements(
        engines=[conversations._conv_engine, conversations._engine]
    ) as statements:
        found = conversations.note_continuation_target(automation.id, observed)

    assert statements == []
    assert found is True


async def test_keeps_a_fork_of_an_automation_session(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A human fork of an automation session is a human session, kept by the sweep.

    The fork path drops the creation-time origin label with the rest of the
    automation labels, so the fork is not automation-created however idle it
    gets; the automation session itself is still archived.
    """
    automation = _automation_session(conversations, "task-1")
    fork = conversations.fork_conversation(automation.id)
    with conversations._conv_session("test_setup") as session:
        row = session.get(SqlConversation, (0, fork.id))
        assert row is not None
        row.updated_at = _T0  # The fork is as idle as its source.

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 1
    assert _is_archived(conversations, automation)
    assert not _is_archived(conversations, fork)


async def test_keeps_a_formerly_continued_interactive_session(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A human session a task used to continue is never automation-created.

    The per-run label is stamped on whatever session the task continues — a
    human-created one included — so it proves automation work, not creation.
    After the task retargets away, that session and anything it created must
    stay: only the creation-time origin label marks automation creation.
    """
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY

    formerly_continued = conversations.create_conversation(
        labels={SCHEDULED_TASK_RUN_LABEL_KEY: "run-1"}, title="a person's continued chat"
    )
    its_child = _child_of(conversations, formerly_continued)
    kept = _automation_session(conversations, "task-1")

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 1
    assert not _is_archived(conversations, formerly_continued)
    assert not _is_archived(conversations, its_child)
    assert _is_archived(conversations, kept)


async def test_keeps_a_descendant_whose_ancestor_is_recently_active(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """An unarchived chain member kept for any reason keeps everything below it."""
    automation = _automation_session(conversations, "task-1")
    child = _child_of(conversations, automation)
    _bump_updated_at(conversations, automation, _SWEEP_AT - 10)

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 0
    assert not _is_archived(conversations, automation)
    assert not _is_archived(conversations, child)


async def test_keeps_a_child_whose_creator_was_restored_after_the_scan(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A creator restored after the scan snapshot protects its descendants.

    The snapshot saw the creator archived and skipped it, but the write
    passes every verified ancestor under its locks: the restored row is
    decided again there, and the restore counts as activity inside the
    window.
    """
    automation = _automation_session(conversations, "task-1")
    child = _child_of(conversations, automation)
    conversations.update_conversation(automation.id, archived=True)
    page = conversations.scan_sessions_page(limit=100)
    # The person restores the creator between the scan and the write; the
    # frozen creation clock stamps the restore's activity at the sweep time.
    conversations.update_conversation(automation.id, archived=False)
    _bump_updated_at(conversations, automation, _SWEEP_AT - 10)

    archived = await _archiver(conversations, tasks).sweep_page(
        page, idle_before=_SWEEP_AT - _WINDOW
    )

    assert archived == 0
    assert not _is_archived(conversations, automation)
    assert not _is_archived(conversations, child)


async def test_archives_a_child_whose_ancestry_is_already_archived(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """An archived ancestor does not protect a still-listed child of it."""
    automation = _automation_session(conversations, "task-1")
    child = _child_of(conversations, automation)
    conversations.update_conversation(automation.id, archived=True)

    archived = await _archiver(conversations, tasks).sweep_once()

    assert archived == 1
    assert _is_archived(conversations, child)


async def test_archives_in_bounded_batches_across_pages(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A sweep pages the scan and still covers every eligible session."""
    sessions = [_automation_session(conversations, f"task-{index}") for index in range(3)]

    archived = await _archiver(conversations, tasks, session_page_size=1).sweep_once()

    assert archived == 3
    assert all(_is_archived(conversations, session) for session in sessions)


async def test_unarchiving_restores_an_automatically_archived_session(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """The sweep's archive is the ordinary reversible one."""
    automation = _automation_session(conversations, "task-1")
    await _archiver(conversations, tasks).sweep_once()
    assert _is_archived(conversations, automation)

    restored = conversations.update_conversation(automation.id, archived=False)

    assert restored is not None and not restored.archived


# ── the live gate, shutdown and helpers ──────────────────────────────────────


async def test_shutdown_logs_a_failed_sweep_without_raising(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """Shutdown reports a sweep's database failure instead of re-raising it.

    Shutdown runs inside the lifespan's cleanup sequence; a retention failure
    must not interrupt the rest of that cleanup.
    """
    archiver = _archiver(conversations, tasks)

    async def failing_sweep() -> int:
        raise RuntimeError("database is down")

    failed = asyncio.create_task(failing_sweep())
    await asyncio.sleep(0)  # Let the sweep fail before shutdown sees it.

    await archiver.shutdown()  # Must log the failure, not raise it.

    assert failed.done() and failed.exception() is not None


# ── the live gate and helpers ────────────────────────────────────────────────


async def test_a_flag_off_sweep_reads_nothing(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """The live gate is checked before any I/O, so turning the flag off stops the sweeps."""
    _automation_session(conversations, "task-1")
    archiver = AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=_WINDOW,
        sweep_interval_s=30,
        enabled=lambda: False,
        clock=lambda: _SWEEP_AT,
    )

    with recorded_statements(
        engines=[conversations._conv_engine, conversations._engine]
    ) as statements:
        assert await archiver.sweep_once() == 0

    assert statements == []


async def test_a_closed_gate_at_startup_starts_retention_when_it_opens(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """The scheduler poll trigger starts retention at the first due poll after the flag opens.

    Covers the off-at-startup to enabled-live transition: while the gate is
    closed the polls read nothing, and once it opens the next polls arm and
    run a sweep — with no timer of the archiver's own.
    """
    automation = _automation_session(conversations, "task-1")
    gate = {"open": False}
    clock = {"now": _SWEEP_AT}
    archiver = AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=_WINDOW,
        sweep_interval_s=30,
        enabled=lambda: gate["open"],
        clock=lambda: clock["now"],
    )

    with recorded_statements(
        engines=[conversations._conv_engine, conversations._engine]
    ) as statements:
        for _ in range(3):  # Polls while the flag is off read nothing.
            await archiver.poll_due()
    assert statements == []

    gate["open"] = True
    await archiver.poll_due()  # Spawns the enablement backfill; no sweep yet.
    assert archiver._backfill_task is not None
    await asyncio.wait_for(archiver._backfill_task, 10)
    await archiver.poll_due()  # Arms a random part of one interval.
    clock["now"] += 31
    await archiver.poll_due()
    sweep = archiver._sweep_task
    assert sweep is not None
    await asyncio.wait_for(sweep, 10)

    assert _is_archived(conversations, automation)


async def test_a_due_poll_holds_the_next_sweep_while_one_runs(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """A still-running sweep is not joined or doubled by the next due poll."""
    _automation_session(conversations, "task-1")  # The sweep has real work to hold.
    gate = {"open": True}
    release = asyncio.Event()
    archiver = AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=_WINDOW,
        sweep_interval_s=30,
        enabled=lambda: gate["open"],
        clock=lambda: _SWEEP_AT,
    )
    # Complete the enablement backfill so the polls go straight to sweeps.
    await archiver.poll_due()
    assert archiver._backfill_task is not None
    await asyncio.wait_for(archiver._backfill_task, 10)

    original = archiver.sweep_page

    async def held_page(*args: object, **kwargs: object) -> int:
        await release.wait()
        return await original(*args, **kwargs)  # type: ignore[arg-type]

    archiver.sweep_page = held_page  # type: ignore[method-assign]
    await archiver.poll_due()  # Arms the interval.
    # Advance the clock past the interval on every poll; the sweep starts.
    for _ in range(2):
        archiver._next_sweep_at = _SWEEP_AT - 1  # due now
        await archiver.poll_due()
    first = archiver._sweep_task
    assert first is not None and not first.done()

    archiver._next_sweep_at = _SWEEP_AT - 1  # another due poll while it runs
    await archiver.poll_due()
    assert archiver._sweep_task is first  # held, not doubled

    release.set()
    await asyncio.wait_for(first, 10)
    assert first.cancelled() is False


async def test_a_gate_that_closes_mid_sweep_stops_after_the_current_page(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """Only one bounded page of work outruns a gate that closes mid-sweep."""
    created = [
        _automation_session(conversations, "task-1"),
        _automation_session(conversations, "task-2"),
    ]
    # The walk is in primary-key order, so the first page holds the lower id.
    first, second = sorted(created, key=lambda c: c.id)
    # Gate calls, in order: the first session page, then the second — which
    # never runs.
    checks = iter([True, False, False])

    archiver = AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=_WINDOW,
        sweep_interval_s=30,
        enabled=lambda: next(checks, False),
        clock=lambda: _SWEEP_AT,
        session_page_size=1,
    )

    archived = await archiver.sweep_once()

    assert archived == 1
    assert _is_archived(conversations, first)
    assert not _is_archived(conversations, second)


def test_sweep_interval_tracks_the_window():
    assert sweep_interval_seconds(60, 15) == 30
    assert sweep_interval_seconds(3600, 15) == 1800
    assert sweep_interval_seconds(30 * 86400, 15) == 1800
    assert sweep_interval_seconds(20, 30) == 30


def test_zero_idle_seconds_is_rejected(
    conversations: SqlAlchemyConversationStore, tasks: SqlAlchemyScheduledTaskStore
) -> None:
    """The archiver exists only for an enabled window; 0 means no loop at all."""
    with pytest.raises(ValueError, match="idle_seconds"):
        _archiver(conversations, tasks, idle_seconds=0)
