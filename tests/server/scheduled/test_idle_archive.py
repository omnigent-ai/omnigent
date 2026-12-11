"""Tests for :mod:`omnigent.server.scheduled.idle_archive`.

Real SQLite stores back every row: the sweep's decisions run against the same
label, live-state and updated_at persistence the server reads. Only time is
frozen — sessions are created at a fixed epoch and each sweep runs at a chosen
later one.
"""

from __future__ import annotations

import uuid

import pytest

from omnigent.db.db_models import SqlConversation, SqlConversationLabel, workspace_scope
from omnigent.entities import Conversation
from omnigent.server.scheduled.idle_archive import (
    AutomationIdleArchiver,
    sweep_interval_seconds,
)
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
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
    return conversations.create_conversation(labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: origin})


def _child_of(conversations: SqlAlchemyConversationStore, creator: Conversation) -> Conversation:
    return conversations.create_conversation(labels={CREATED_BY_SESSION_LABEL_KEY: creator.id})


def _continued_task(
    tasks: SqlAlchemyScheduledTaskStore,
    target: Conversation,
    *,
    seed: str,
    workspace: int = 0,
) -> None:
    """Any scheduled task that continues *target* protects it from the sweep."""
    create = {
        "scheduled_task_id": _uid(seed),
        "name": "continue the run",
        "prompt": "p",
        "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "user_id": None,
        "agent_id": _uid("agent"),
        "timezone": "UTC",
        "session_mode": "continue",
        "session_id": target.id,
    }
    if workspace:
        with workspace_scope(workspace):
            tasks.create(**create)
    else:
        tasks.create(**create)


def _archiver(
    conversations: SqlAlchemyConversationStore,
    tasks: SqlAlchemyScheduledTaskStore,
    *,
    now: int = _SWEEP_AT,
    idle_seconds: int = _WINDOW,
    session_page_size: int = 200,
) -> AutomationIdleArchiver:
    async def _no_sleep(seconds: float) -> None:
        raise AssertionError(f"the sweep loop should not sleep during a test ({seconds}s)")

    return AutomationIdleArchiver(
        conversations=conversations,
        scheduled_tasks=tasks,
        idle_seconds=idle_seconds,
        sweep_interval_s=30,
        enabled=lambda: True,
        clock=lambda: now,
        sleep=_no_sleep,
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
    continued = _automation_session(conversations, "task-1")
    _continued_task(tasks, continued, seed="t_continued")
    free = _automation_session(conversations, "task-2")
    with workspace_scope(7):
        tenant_continued = _automation_session(conversations, "task-3")
        tenant_free = _automation_session(conversations, "task-4")
    _continued_task(tasks, tenant_continued, seed="t_tenant", workspace=7)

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
        page, idle_before=_SWEEP_AT - _WINDOW, target_cache={}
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
        page, idle_before=_SWEEP_AT - _WINDOW, target_cache={}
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
    conversations.set_session_live_status(automation.id, "running")

    archived = await _archiver(conversations, tasks).sweep_page(
        page, idle_before=_SWEEP_AT - _WINDOW, target_cache={}
    )

    assert archived == 0
    assert not _is_archived(conversations, automation)
    assert not _is_archived(conversations, child)
    assert not _is_archived(conversations, grandchild)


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
    checks = iter([True, False, False, False])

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
