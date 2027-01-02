"""Tests for :class:`SqlAlchemyScheduledTaskStore`.

Exercises ``create``, ``get``, ``list``, ``list_active_all_workspaces``, ``update``,
``delete`` and the run methods (``create_run`` / ``list_runs``) against a real
SQLite database.
"""

from __future__ import annotations

import itertools
import json
import random
import re
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, make_url
from sqlalchemy.orm import Session

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.scheduled.schedule import (
    DEFERRED_START_DEADLINE_S,
    PAUSING_STARTUP_ERROR_CODES,
    next_scheduled_time,
    timer_rule,
)
from omnigent.stores.scheduled_task_store import LatestRunSummary, ScheduledTaskStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
    SqlAlchemyScheduledTaskStore,
    SqlScheduledTask,
)
from tests._helpers.statements import recorded_statements

pytestmark = pytest.mark.usefixtures("frozen_recurrence_clock")


# scheduled_tasks.id / scheduled_task_runs.id / scheduled_task_id are Uuid16
# columns (16 raw bytes), read back as bare 32-char hex strings. ``_uid`` maps a
# readable seed to a deterministic bare-hex UUID so tests stay legible while the
# store still round-trips real UUIDs. agent_id / user_id / conversation_id
# stay plain strings — those columns are still ``String``.
def _uid(seed: str) -> str:
    """Deterministic bare 32-char hex UUID string from a short readable seed."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, seed).hex


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyScheduledTaskStore:
    """A fresh :class:`SqlAlchemyScheduledTaskStore` backed by the test SQLite DB.

    :param db_uri: Per-test SQLite URI from the root conftest fixture.
    :returns: A ready-to-use :class:`SqlAlchemyScheduledTaskStore` instance.
    """
    return SqlAlchemyScheduledTaskStore(db_uri)


@contextmanager
def _task_selects(store: SqlAlchemyScheduledTaskStore) -> Iterator[list[tuple[str, Any]]]:
    """Record the ``scheduled_tasks`` reads, with parameters, that a block runs."""
    statements: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, params: Any, *_: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "FROM scheduled_tasks" in statement:
            statements.append((statement, params))

    sa.event.listen(store._engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", record)


def _assert_sqlite_seeks(
    store: SqlAlchemyScheduledTaskStore, statements: list[tuple[str, Any]], index: str
) -> None:
    """Each statement is limited and, on SQLite, seeks *index* without a sort of its own."""
    assert statements and all("LIMIT" in statement for statement, _ in statements)
    if store._engine.dialect.name != "sqlite":
        return
    with store._engine.connect() as connection:
        for statement, params in statements:
            plan = str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params).all())
            assert index in plan and "TEMP B-TREE" not in plan, plan


# ── create / get ────────────────────────────────────────────────────────────


def test_create_returns_scheduled_task_with_all_fields(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``create`` echoes every field back, round-tripping the JSON columns."""
    task = store.create(
        scheduled_task_id=_uid("st_1"),
        name="nightly triage",
        prompt="Triage the inbox",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="alice@example.com",
        agent_id=_uid("ag_abc"),
        timezone="America/Los_Angeles",
        model_override="claude-opus-4-7",
        reasoning_effort="high",
        permission_mode="acceptEdits",
        mcp_services=("github", "linear"),
        notifications=False,
        session_mode="continue",
        session_id=_uid("conv_abc"),
        workspace="/home/alice/repo",
        base_branch="HEAD",
        host_id=_uid("host_abc123"),
        project_id=_uid("proj_abc"),
        delegation_ref="workspaces/1/omnigent-scheduled-tasks/st_1/delegations/owner",
    )
    assert task.id == _uid("st_1")
    assert task.workspace_id == 0
    assert task.name == "nightly triage"
    assert task.prompt == "Triage the inbox"
    assert task.rrule == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    assert task.user_id == "alice@example.com"
    assert task.agent_id == _uid("ag_abc")
    assert task.timezone == "America/Los_Angeles"
    assert task.model_override == "claude-opus-4-7"
    assert task.reasoning_effort == "high"
    assert task.permission_mode == "acceptEdits"
    assert task.mcp_services == ("github", "linear")
    assert task.notifications is False
    assert task.session_mode == "continue"
    assert task.session_id == _uid("conv_abc")
    assert task.workspace == "/home/alice/repo"
    assert task.base_branch == "HEAD"
    assert task.execution_target == "connected_host"
    assert task.host_id == _uid("host_abc123")
    assert task.project_id == _uid("proj_abc")
    assert task.delegation_ref == "workspaces/1/omnigent-scheduled-tasks/st_1/delegations/owner"
    stored = store.get(_uid("st_1"))
    assert stored is not None and stored.delegation_ref == task.delegation_ref
    assert task.state == "active"
    assert task.last_run_at is None
    assert task.last_run_conversation_id is None
    assert task.created_at > 0
    assert task.updated_at is None


def test_create_minimal_defaults(store: SqlAlchemyScheduledTaskStore) -> None:
    """Optional fields default sensibly (None overrides)."""
    task = store.create(
        scheduled_task_id=_uid("st_min"),
        name="minimal",
        prompt="do a thing",
        rrule="FREQ=MINUTELY",
        user_id="bob@example.com",
        agent_id=_uid("ag_min"),
        timezone="UTC",
    )
    assert task.model_override is None
    assert task.reasoning_effort is None
    assert task.permission_mode is None
    assert task.notifications is True
    assert task.session_mode == "new"
    assert task.session_id is None
    assert task.workspace is None
    assert task.base_branch is None
    assert task.execution_target == "connected_host"
    assert task.host_id is None
    assert task.delegation_ref is None
    assert task.state == "active"
    assert task.kind == "automation"
    # A create that names no team, as every one before the field did, reads as personal.
    assert task.owner_team is None


@pytest.mark.parametrize(
    "owner_team",
    [None, "platform", "t" * 128, "😀" * 128],
    ids=["personal", "team", "longest", "longest_unicode"],
)
def test_owner_team_is_written_at_create_and_kept_on_every_read(
    store: SqlAlchemyScheduledTaskStore, owner_team: str | None
) -> None:
    """A task keeps the team it was created for, beside its creator; no update can change it."""
    created = store.create(
        scheduled_task_id=_uid("st_team"),
        name="team watcher",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="alice@example.com",
        agent_id=_uid("ag"),
        timezone="UTC",
        owner_team=owner_team,
    )
    assert (created.owner_team, created.user_id) == (owner_team, "alice@example.com")
    assert store.get(created.id).owner_team == owner_team
    assert store.get_many([created.id])[created.id].owner_team == owner_team
    assert [task.owner_team for task in store.list()] == [owner_team]
    # An update of other fields, like one from a server without the field, leaves it.
    updated = store.update(created.id, name="renamed", state="paused")
    assert updated is not None and updated.owner_team == owner_team
    with pytest.raises(TypeError):
        store.update(created.id, owner_team="another-team")  # type: ignore[call-arg]
    assert store.get(created.id).owner_team == owner_team


_REMINDER_RULE = "FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=14;BYHOUR=15;BYMINUTE=0;BYSECOND=0;COUNT=1"


def _reminder_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "name": "Reminder: check CI",
        "prompt": "check CI",
        "rrule": _REMINDER_RULE,
        "user_id": "u",
        "agent_id": _uid("ag"),
        "timezone": "UTC",
        "session_mode": "continue",
        "session_id": _uid("conv"),
        "kind": "reminder",
    }
    fields.update(overrides)
    return fields


def test_a_reminder_round_trips(store: SqlAlchemyScheduledTaskStore) -> None:
    created = store.create(scheduled_task_id=_uid("st_reminder"), **_reminder_fields())
    assert created.kind == "reminder"
    assert store.get(created.id).kind == "reminder"


@pytest.mark.parametrize(
    "overrides",
    [
        {"rrule": "FREQ=MINUTELY"},
        {"session_id": None},
        # Keeps the session, so only the session mode disqualifies it.
        {"session_mode": "new"},
    ],
    ids=["recurring", "no_session", "new_session_mode"],
)
def test_create_refuses_a_reminder_that_does_not_fit(
    store: SqlAlchemyScheduledTaskStore, overrides: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="a reminder needs"):
        store.create(scheduled_task_id=_uid("st_bad_reminder"), **_reminder_fields(**overrides))
    assert store.list() == []


def test_create_rejects_an_unknown_kind(store: SqlAlchemyScheduledTaskStore) -> None:
    with pytest.raises(ValueError, match=r"scheduled_tasks\.kind"):
        store.create(scheduled_task_id=_uid("st_bad_kind"), **_reminder_fields(kind="trigger"))


@pytest.mark.parametrize(
    "edit",
    [
        {"rrule": "FREQ=MINUTELY"},
        {"session_id": None},
        # Keeps the session, so only the session mode disqualifies it.
        {"session_mode": "new"},
    ],
    ids=["recurs", "leaves_its_session", "new_session_mode"],
)
def test_an_edit_that_stops_a_reminder_fitting_makes_it_an_automation(
    store: SqlAlchemyScheduledTaskStore, edit: dict[str, Any]
) -> None:
    task_id = store.create(scheduled_task_id=_uid("st_demote"), **_reminder_fields()).id
    assert store.update(task_id, name="renamed").kind == "reminder"
    assert store.update(task_id, **edit).kind == "automation"
    # Restoring the old shape does not make it a reminder again.
    restored = store.update(
        task_id, rrule=_REMINDER_RULE, session_mode="continue", session_id=_uid("conv")
    )
    assert restored.kind == "automation"


@pytest.mark.parametrize(
    "arrival", ["on_time", "one_second_early", "at_the_minute", "late", "late_and_exhausted"]
)
def test_first_run_at_is_checked_against_the_saved_schedule(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    from datetime import UTC, datetime

    from omnigent.stores.scheduled_task_store import (
        ScheduledTaskFirstRunMismatchError,
        sqlalchemy_store,
    )
    from omnigent.tools.builtins.scheduled_tasks import reminder_rrule

    store.configure_dispatch(True)
    fire_at = 1_800_000_000 + 7200 - (1_800_000_000 + 7200) % 60
    when = datetime.fromtimestamp(fire_at, UTC)
    rule = reminder_rrule(when)
    if arrival == "late_and_exhausted":
        # Ends at the requested minute, so a late create leaves no run at all.
        rule = rule.replace(";COUNT=1", f";UNTIL={when.strftime('%Y%m%dT%H%M%SZ')}")
    # A run must fall strictly after creation, so a task created at its minute is late.
    created_at = {
        "on_time": fire_at - 7200,
        "one_second_early": fire_at - 1,
        "at_the_minute": fire_at,
    }.get(arrival, fire_at + 1)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: created_at)
    fields = _reminder_fields(rrule=rule, kind="automation", first_run_at=fire_at)
    if arrival in ("on_time", "one_second_early"):
        task = store.create(scheduled_task_id=_uid("st_first_run"), **fields)
        assert task.next_run_at == fire_at
        return
    with pytest.raises(ScheduledTaskFirstRunMismatchError) as caught:
        store.create(scheduled_task_id=_uid("st_first_run"), **fields)
    assert caught.value.expected == fire_at
    # A late COUNT=1 rule would move to the same minute a year later; nothing is saved.
    if arrival != "late_and_exhausted":
        assert caught.value.actual is not None and caught.value.actual > fire_at
    else:
        assert caught.value.actual is None
    assert store.list() == []


# ── state enum ────────────────────────────────────────────────────────────────


def test_state_round_trips_as_string(store: SqlAlchemyScheduledTaskStore) -> None:
    """Every valid state name survives the string→int→string round trip.

    The entity exposes ``state`` as a string; the column stores an int code.
    """
    for i, name in enumerate(("active", "paused", "deleted")):
        task = store.create(
            scheduled_task_id=_uid(f"st_state_{i}"),
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state=name,
        )
        assert task.state == name
        assert isinstance(task.state, str)


def test_create_rejects_invalid_state(store: SqlAlchemyScheduledTaskStore) -> None:
    """An unknown state name is rejected by the codec (never reaches the DB)."""
    with pytest.raises(ValueError, match=r"scheduled_tasks\.state"):
        store.create(
            scheduled_task_id=_uid("st_badstate"),
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state="bogus",
        )


def test_update_host_id_reads_back(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating ``host_id`` reads the new value back."""
    store.create(
        scheduled_task_id=_uid("st_upd_host"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_upd_host"), host_id=_uid("host_xyz"))
    assert updated is not None
    assert updated.execution_target == "connected_host"
    assert updated.host_id == _uid("host_xyz")


def test_execution_target_managed_sandbox_round_trips(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A managed_sandbox task persists and reads back, and update can switch it."""
    created = store.create(
        scheduled_task_id=_uid("st_managed"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        execution_target="managed_sandbox",
    )
    assert created.execution_target == "managed_sandbox"
    assert store.get(_uid("st_managed")).execution_target == "managed_sandbox"
    # Switch back to connected_host via update.
    switched = store.update(_uid("st_managed"), execution_target="connected_host")
    assert switched is not None
    assert switched.execution_target == "connected_host"


def test_update_workspace_explicit_null_clears_it(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update(workspace=None)`` clears the workspace; omitting it leaves it.

    Regression for the managed-switch round-trip: clearing a pinned workspace
    must be possible so switching a task to managed execution (which unpins both
    host and workspace) doesn't strand a workspace-without-host.
    """
    store.create(
        scheduled_task_id=_uid("st_ws"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        workspace="/repo",
        base_branch="HEAD",
        host_id=_uid("h"),
    )
    # Omitting workspace leaves it unchanged.
    unchanged = store.update(_uid("st_ws"), name="renamed")
    assert unchanged is not None and unchanged.workspace == "/repo"
    assert unchanged.base_branch == "HEAD"
    # Explicit None clears both host and workspace (the managed-switch shape).
    cleared = store.update(_uid("st_ws"), host_id=None, workspace=None, base_branch=None)
    assert cleared is not None
    assert cleared.workspace is None
    assert cleared.base_branch is None
    assert cleared.host_id is None


def test_workflow_id_round_trips_and_clears(store: SqlAlchemyScheduledTaskStore) -> None:
    """The saved workflow a task runs reads back, stays unless updated, and clears to None."""
    workflow_id = _uid("wf")
    created = store.create(
        scheduled_task_id=_uid("st_wf"),
        name="n",
        prompt="p",
        rrule="FREQ=DAILY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        workflow_id=workflow_id,
    )
    assert created.workflow_id == workflow_id
    assert store.get(_uid("st_wf")).workflow_id == workflow_id
    renamed = store.update(_uid("st_wf"), name="renamed")
    assert renamed is not None and renamed.workflow_id == workflow_id
    cleared = store.update(_uid("st_wf"), workflow_id=None)
    assert cleared is not None and cleared.workflow_id is None


def test_update_state_reads_back(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating ``state`` to ``paused`` reads back ``paused``."""
    store.create(
        scheduled_task_id=_uid("st_upd_state"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_upd_state"), state="paused")
    assert updated is not None
    assert updated.state == "paused"


# ── recurring trigger (rrule) ─────────────────────────────────────────────────


def test_create_recurring_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """A recurring task sets ``rrule``."""
    task = store.create(
        scheduled_task_id=_uid("st_recur"),
        name="recurring",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    assert task.rrule == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"


def test_update_changes_rrule(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating with a new ``rrule`` reschedules the recurring trigger."""
    store.create(
        scheduled_task_id=_uid("st_recron"),
        name="n",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_recron"), rrule="FREQ=DAILY;BYHOUR=0;BYMINUTE=0")
    assert updated is not None
    assert updated.rrule == "FREQ=DAILY;BYHOUR=0;BYMINUTE=0"


def test_get_returns_created_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """``get`` returns a previously created task."""
    store.create(
        scheduled_task_id=_uid("st_get"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag_1"),
        timezone="UTC",
    )
    fetched = store.get(_uid("st_get"))
    assert fetched is not None
    assert fetched.id == _uid("st_get")


def test_get_missing_returns_none(store: SqlAlchemyScheduledTaskStore) -> None:
    """``get`` returns ``None`` for an unknown id."""
    assert store.get(_uid("st_nope")) is None


def test_get_many_reads_the_workspaces_tasks_by_id(store: SqlAlchemyScheduledTaskStore) -> None:
    """Deleted tasks come back with their state; unknown and other workspaces' ids don't."""

    def create(seed: str) -> str:
        return store.create(
            scheduled_task_id=_uid(seed),
            name=seed,
            prompt="p",
            rrule="FREQ=DAILY",
            user_id="u",
            agent_id=_uid("ag_1"),
            timezone="UTC",
        ).id

    live, deleted = create("st_live"), create("st_deleted")
    assert store.update(deleted, state="deleted")
    with workspace_scope(7):
        elsewhere = create("st_elsewhere")

    found = store.get_many([live, deleted, live, elsewhere, _uid("st_nope")])
    assert {task_id: task.state for task_id, task in found.items()} == {
        live: "active",
        deleted: "deleted",
    }
    assert store.get_many([]) == {}


# ── list / list_active_all_workspaces ─────────────────────────────────────────


def test_list_orders_by_created_at_then_id(store: SqlAlchemyScheduledTaskStore) -> None:
    """``list`` returns all tasks ordered by ``created_at, id``.

    ``created_at`` is integer seconds, so two back-to-back creates tie on it and
    the tiebreak is ``id`` ASC. ``Uuid16`` orders by raw bytes, so pick two ids
    whose byte order is deterministic (``…aa`` < ``…bb``). Ids are bare 32-char
    hex, matching what the store reads back.
    """
    id_a = "000000000000000000000000000000aa"
    id_b = "000000000000000000000000000000bb"
    store.create(
        scheduled_task_id=id_a,
        name="a",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.create(
        scheduled_task_id=id_b,
        name="b",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    ids = [r.id for r in store.list()]
    assert ids == [id_a, id_b]


def test_task_lists_exclude_deleted(store: SqlAlchemyScheduledTaskStore) -> None:
    """General lists keep paused tasks; the boot scan returns only active tasks."""
    store.create(
        scheduled_task_id=_uid("st_active"),
        name="active",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        state="active",
    )
    for i, other_state in enumerate(("paused", "deleted")):
        store.create(
            scheduled_task_id=_uid(f"st_{other_state}"),
            name=other_state,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state=other_state,
        )
    # A team's task is no person's, its creator's included.
    store.create(
        scheduled_task_id=_uid("st_team"),
        name="team",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        state="paused",
        owner_team="team",
    )
    active_ids = [r.id for r in store.list_active_all_workspaces()]
    assert active_ids == [_uid("st_active")]
    expected_ids = {_uid("st_active"), _uid("st_paused")}
    assert {task.id for task in store.list()} == expected_ids | {_uid("st_team")}
    assert {task.id for task in store.list(owner_user_id="u")} == expected_ids
    assert store.list(owner_user_id="another-user") == []
    assert store.get(_uid("st_deleted")).state == "deleted"


def test_owner_task_pages_are_bounded_and_keep_null_owners(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Connection summaries can page one owner without reading another owner's tasks. A
    team's task is no person's, so it is charged to the scan budget like a deleted one."""
    for index, owner in enumerate((None, None, "other", None, None, None, "other")):
        store.create(
            scheduled_task_id=_uid(f"owner_page_{index}"),
            name=f"task {index}",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id=owner,
            agent_id=_uid("ag"),
            timezone="UTC",
            schedule_anchor=index + 1,
            state="deleted" if index < 2 else "active",
            owner_team="team" if index > 4 else None,
        )
    with _task_selects(store) as null_owner_reads:
        first, cursor, examined = store.list_owner_page(None, limit=2, kinds=("automation",))
        assert first == [] and examined == 2
        assert cursor is not None
        second, cursor, examined = store.list_owner_page(
            None, after=cursor, limit=2, kinds=("automation",)
        )
        assert [task.name for task in second] == ["task 3", "task 4"] and examined == 2
        assert cursor is not None
        last, cursor, examined = store.list_owner_page(
            None, after=cursor, limit=2, kinds=("automation",)
        )
    assert last == [] and cursor is None and examined == 1
    # Each page seeks the owner's index range in order, however many rows other owners have.
    _assert_sqlite_seeks(store, null_owner_reads, "ix_scheduled_tasks_kind_scope")
    with _task_selects(store) as every_kind_reads:
        other, cursor, _ = store.list_owner_page("other", limit=3)
    assert [task.name for task in other] == ["task 2"] and cursor is None
    _assert_sqlite_seeks(store, every_kind_reads, "ix_scheduled_tasks_user_scope")


def test_list_active_all_workspaces_includes_tenant_tasks(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Scheduler startup can discover active tasks outside ambient workspace 0."""
    with workspace_scope(42):
        task_42 = store.create(
            scheduled_task_id=_uid("st_active_ws42"),
            name="tenant",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    with workspace_scope(7):
        store.create(
            scheduled_task_id=_uid("st_paused_ws7"),
            name="paused",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
            state="paused",
        )

    tasks = store.list_active_all_workspaces()

    assert [(t.workspace_id, t.id) for t in tasks] == [(42, task_42.id)]


def test_list_active_all_workspaces_pages_beyond_batch_size(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The scheduler-boot scan returns EVERY active task by keyset-paging
    internally — no silent cap that would leave tasks beyond one batch un-armed.

    Tasks with and without a saved next run, across workspaces, each page on the
    due index in batches, so no batch re-sorts the active tasks it skips.
    """
    store._active_boot_batch_size = 3  # force multiple pages in both walks
    created_ids: list[str] = []
    for i in range(17):
        # Odd tasks save a next run, even ones leave it unset as legacy timers do.
        store.configure_dispatch(i % 2 == 1)
        with workspace_scope(5 if i < 9 else 6):
            task = store.create(
                scheduled_task_id=_uid(f"st_boot_{i:03d}"),
                name=f"n{i}",
                prompt="p",
                rrule="FREQ=MINUTELY",
                user_id="u",
                agent_id=_uid("ag"),
                timezone="UTC",
                state="paused" if i % 5 == 0 else "active",
            )
        if task.state == "active":
            created_ids.append(task.id)
    assert {task.next_run_at is None for task in store.list_active_all_workspaces()} == {
        True,
        False,
    }

    with _task_selects(store) as statements:
        returned_ids = [t.id for t in store.list_active_all_workspaces()]

    assert sorted(returned_ids) == sorted(created_ids)  # no gaps, no dupes
    # 7 unscheduled and 6 scheduled active tasks; each walk ends on a short batch.
    assert len(statements) == 6
    _assert_sqlite_seeks(store, statements, "ix_scheduled_tasks_due")


def test_list_active_all_workspaces_reads_a_task_moved_mid_scan(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task rescheduled later between batches is read again, and the scan still ends."""
    store._active_boot_batch_size = 2
    store.configure_dispatch(True)
    ids = [_due_task(store, f"moved_{index}").id for index in range(3)]
    with store._engine.begin() as connection:
        for task_id, next_run_at in zip(ids, (100, 200, 300), strict=True):
            connection.execute(
                sa.update(SqlScheduledTask)
                .where(SqlScheduledTask.id == task_id)
                .values(next_run_at=next_run_at)
            )
    scheduled_pages = 0

    def reschedule_after_first_page(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        nonlocal scheduled_pages
        if "FROM scheduled_tasks" not in statement or "IS NOT NULL" not in statement:
            return
        scheduled_pages += 1
        assert scheduled_pages < 10, "the boot scan stopped advancing"
        if scheduled_pages == 1:
            with store._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlScheduledTask)
                    .where(SqlScheduledTask.id == ids[1])
                    .values(next_run_at=400)
                )

    sa.event.listen(store._engine, "after_cursor_execute", reschedule_after_first_page)
    try:
        tasks = store.list_active_all_workspaces()
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", reschedule_after_first_page)

    assert sorted(task.id for task in tasks) == sorted(ids)
    moved = next(task for task in tasks if task.id == ids[1])
    # Databases that read the scan from one snapshot never see the move.
    assert moved.next_run_at in (200, 400)


# ── update ────────────────────────────────────────────────────────────────────


def test_update_changes_fields_and_stamps_updated_at(store: SqlAlchemyScheduledTaskStore) -> None:
    """``update`` mutates supplied fields and sets ``updated_at``."""
    store.create(
        scheduled_task_id=_uid("st_u"),
        name="before",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    updated = store.update(
        _uid("st_u"),
        name="after",
        rrule="FREQ=DAILY;BYHOUR=0;BYMINUTE=0",
        state="paused",
        last_run_at=1700000000,
        last_run_conversation_id=_uid("conv_x"),
        notifications=False,
    )
    assert updated is not None
    assert updated.name == "after"
    assert updated.rrule == "FREQ=DAILY;BYHOUR=0;BYMINUTE=0"
    assert updated.base_branch is None
    assert updated.notifications is False
    assert updated.state == "paused"
    assert updated.last_run_at == 1700000000
    assert updated.last_run_conversation_id == _uid("conv_x")
    assert updated.updated_at is not None


def test_update_rebinds_agent_and_keeps_run_history(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update(agent_id=...)`` switches the harness without touching past runs.

    This is what makes an in-place harness switch preferable to recreating the
    task: the run rows stay attached to the same task id.
    """
    store.create(
        scheduled_task_id=_uid("st_rebind"),
        name="n",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag_old"),
        timezone="UTC",
    )
    store.create_run(
        run_id=_uid("sr_old"),
        scheduled_task_id=_uid("st_rebind"),
        status="succeeded",
        scheduled_at=100,
        conversation_id=_uid("conv_old"),
        fired_at=101,
        finished_at=102,
    )

    updated = store.update(_uid("st_rebind"), agent_id=_uid("ag_new"))
    assert updated is not None
    assert updated.agent_id == _uid("ag_new")
    assert updated.updated_at is not None
    reread = store.get(_uid("st_rebind"))
    assert reread is not None and reread.agent_id == _uid("ag_new")

    runs, _ = store.list_runs(_uid("st_rebind"))
    assert [r.id for r in runs] == [_uid("sr_old")]
    # The completed run keeps the conversation it actually ran in.
    assert runs[0].conversation_id == _uid("conv_old")


def test_update_omitting_agent_id_leaves_the_binding_unchanged(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An ordinary edit must never silently retarget the harness."""
    store.create(
        scheduled_task_id=_uid("st_keepagent"),
        name="n",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id="u",
        agent_id=_uid("ag_keep"),
        timezone="UTC",
    )
    updated = store.update(_uid("st_keepagent"), name="renamed")
    assert updated is not None
    assert updated.agent_id == _uid("ag_keep")


def test_update_noop_leaves_updated_at_none(store: SqlAlchemyScheduledTaskStore) -> None:
    """An update that changes nothing does not stamp ``updated_at``."""
    store.create(
        scheduled_task_id=_uid("st_noop"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    result = store.update(_uid("st_noop"), name="n")  # same value
    assert result is not None
    assert result.updated_at is None


def test_update_missing_returns_none(store: SqlAlchemyScheduledTaskStore) -> None:
    """Updating an unknown task returns ``None``."""
    assert store.update(_uid("st_missing"), name="x") is None


# ── delete ────────────────────────────────────────────────────────────────────


def test_delete_removes_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """``delete`` removes the row and returns ``True``."""
    store.create(
        scheduled_task_id=_uid("st_del"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    assert store.delete(_uid("st_del")) is True
    assert store.get(_uid("st_del")) is None


def test_delete_missing_returns_false(store: SqlAlchemyScheduledTaskStore) -> None:
    """``delete`` is idempotent — returns ``False`` when nothing was removed."""
    assert store.delete(_uid("st_missing")) is False


# ── default timezone ─────────────────────────────────────────────────────────


def test_legacy_store_can_keep_implementing_only_its_existing_methods() -> None:
    def unsupported(*args: object, **kwargs: object) -> None:
        raise NotImplementedError

    legacy_methods = {
        name: unsupported
        for name in ScheduledTaskStore.__abstractmethods__
        if name not in {"get_default_timezone", "set_default_timezone"}
    }
    legacy_type = type("LegacyScheduledTaskStore", (ScheduledTaskStore,), legacy_methods)
    legacy = legacy_type("memory")

    assert legacy.get_default_timezone(None) is None
    with pytest.raises(NotImplementedError):
        legacy.set_default_timezone(None, "America/Chicago")


def test_default_timezone_is_per_user_and_ignores_unusable_stored_values(
    store: SqlAlchemyScheduledTaskStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recorded zone round-trips per user; an unusable stored value reads as unset."""
    from sqlalchemy import LargeBinary, literal, update
    from sqlalchemy.orm import Session

    from omnigent.db.compression import encode
    from omnigent.db.db_models import SqlPreference
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    assert store.get_default_timezone(None) is None
    store.set_default_timezone(None, "America/Chicago")
    store.set_default_timezone("alice@example.com", "Asia/Tokyo")
    store.set_default_timezone(None, "America/Los_Angeles")
    assert store.get_default_timezone(None) == "America/Los_Angeles"
    assert store.get_default_timezone("alice@example.com") == "Asia/Tokyo"
    assert store.get_default_timezone("bob@example.com") is None
    with workspace_scope(7):
        assert store.get_default_timezone(None) is None
        assert store.get_default_timezone("alice@example.com") is None
        store.set_default_timezone(None, "Asia/Kolkata")
        store.set_default_timezone("alice@example.com", "Europe/Paris")
        assert store.get_default_timezone(None) == "Asia/Kolkata"
        assert store.get_default_timezone("alice@example.com") == "Europe/Paris"
    assert store.get_default_timezone(None) == "America/Los_Angeles"
    assert store.get_default_timezone("alice@example.com") == "Asia/Tokyo"

    for stored in ('"Not/A_Zone"', '"America"', "42", "not json"):
        with Session(store._engine) as session:
            session.execute(
                update(SqlPreference)
                .where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == "local",
                    SqlPreference.key == "scheduled_task_default_timezone",
                )
                .values(value=stored)
            )
            session.commit()
        assert store.get_default_timezone(None) is None, stored

    def unexpected_zone_lookup(key: str) -> None:
        pytest.fail(f"Invalid or oversized storage reached timezone lookup: {key[:40]}")

    for raw in (b"not an envelope", b"\x00\x01bad", encode(json.dumps("x" * 1025))):
        with store._session("seed_invalid_timezone_preference") as session:
            session.execute(
                update(SqlPreference)
                .where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == "local",
                    SqlPreference.key == "scheduled_task_default_timezone",
                )
                .values(value=literal(raw, type_=LargeBinary)),
            )
        with monkeypatch.context() as patch:
            patch.setattr(sqlalchemy_store, "ZoneInfo", unexpected_zone_lookup)
            assert store.get_default_timezone(None) is None
    assert store.get_default_timezone("alice@example.com") == "Asia/Tokyo"
    with workspace_scope(7):
        assert store.get_default_timezone(None) == "Asia/Kolkata"
        assert store.get_default_timezone("alice@example.com") == "Europe/Paris"


# ── runs ──────────────────────────────────────────────────────────────────────


def test_create_run_and_list_runs(store: SqlAlchemyScheduledTaskStore) -> None:
    """Runs are created and listed most-recent-first."""
    store.create(
        scheduled_task_id=_uid("st_runs"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.create_run(
        run_id=_uid("sr_1"),
        scheduled_task_id=_uid("st_runs"),
        status="succeeded",
        scheduled_at=100,
        conversation_id=_uid("conv_1"),
        fired_at=101,
        finished_at=102,
    )
    store.create_run(
        run_id=_uid("sr_2"),
        scheduled_task_id=_uid("st_runs"),
        status="failed",
        scheduled_at=200,
        error="boom",
        error_code="rate_limited",
    )
    runs, next_cursor = store.list_runs(_uid("st_runs"))
    assert next_cursor is None
    assert [r.id for r in runs] == [_uid("sr_2"), _uid("sr_1")]  # scheduled_at DESC
    assert runs[0].status == "failed"
    assert runs[0].error == "boom"
    assert runs[0].error_code == "rate_limited"
    assert runs[1].error_code is None
    assert runs[1].conversation_id == _uid("conv_1")
    assert runs[1].fired_at == 101
    assert runs[1].finished_at == 102


def test_list_runs_cursor_pagination(store: SqlAlchemyScheduledTaskStore) -> None:
    """Paging by (limit, after_id) returns every run exactly once, newest-first,
    with a null cursor on the last page — no gaps, no dupes."""
    store.create(
        scheduled_task_id=_uid("st_page"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    total = 25
    expected_newest_first: list[str] = []
    for i in range(total):
        rid = _uid(f"sr_page_{i:03d}")
        store.create_run(
            run_id=rid,
            scheduled_task_id=_uid("st_page"),
            status="succeeded",
            scheduled_at=1000 + i,
        )
        expected_newest_first.insert(0, rid)

    collected: list[str] = []
    after: str | None = None
    pages = 0
    while True:
        runs, after = store.list_runs(_uid("st_page"), limit=10, after_id=after)
        collected.extend(r.id for r in runs)
        pages += 1
        if after is None:
            break
        assert pages < 10, "pagination did not terminate"

    assert collected == expected_newest_first
    # 25 rows / page 10 -> 3 pages (10, 10, 5), last page has null cursor.
    assert pages == 3


def test_list_run_statuses_reads_the_newest_runs_of_a_range_up_to_its_limit(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Runs scheduled in [since, until) come back newest first, and the read stops at its limit."""
    for seed in ("st_counted", "st_other"):
        store.create(
            scheduled_task_id=_uid(seed),
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    runs = [
        # Before the range, and the first second of it.
        ("st_counted", 8999, "succeeded"),
        ("st_counted", 9000, "succeeded"),
        ("st_counted", 9450, "failed"),
        ("st_counted", 9900, "skipped"),
        ("st_counted", 10799, "running"),
        # The range's end is exclusive, and another task's runs aren't read.
        ("st_counted", 10800, "succeeded"),
        ("st_other", 9000, "failed"),
    ]
    for index, (task, scheduled_at, status) in enumerate(runs):
        store.create_run(
            run_id=_uid(f"sr_counted_{index}"),
            scheduled_task_id=_uid(task),
            status=status,
            scheduled_at=scheduled_at,
        )

    def read(limit: int = 10, since: int = 9000, until: int = 10800) -> list[tuple[int, str]]:
        return store.list_run_statuses(_uid("st_counted"), since=since, until=until, limit=limit)

    assert read() == [(10799, "running"), (9900, "skipped"), (9450, "failed"), (9000, "succeeded")]
    # A limit below the range's runs keeps the ones scheduled latest.
    assert read(limit=2) == [(10799, "running"), (9900, "skipped")]
    assert read(since=0, until=8999) == []
    # The same task ID in another workspace has runs of its own.
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("st_counted"),
            name="n",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("sr_counted_w11"),
            scheduled_task_id=_uid("st_counted"),
            status="failed",
            scheduled_at=9500,
        )
        assert read() == [(9500, "failed")]
    assert read(limit=2) == [(10799, "running"), (9900, "skipped")]

    [(_, plan)] = _bounded_run_reads(store, lambda: read(limit=2))
    # The task-history index gives the range and the order, so the read stops at its limit.
    _assert_seeks(
        plan, "ix_scheduled_task_runs_scheduled_task_id", "scheduled_at>? AND scheduled_at<?"
    )


def test_list_runs_cursor_pagination_ties_on_scheduled_at(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """When many runs share a scheduled_at, the (scheduled_at, id) keyset still
    walks every row once (id tiebreak), proving an id-only cursor would be wrong."""
    store.create(
        scheduled_task_id=_uid("st_ties"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    ids = [_uid(f"sr_tie_{i:03d}") for i in range(15)]
    for rid in ids:
        store.create_run(
            run_id=rid,
            scheduled_task_id=_uid("st_ties"),
            status="succeeded",
            scheduled_at=500,
        )
    expected = sorted(ids, reverse=True)  # id DESC when scheduled_at is equal

    collected: list[str] = []
    after: str | None = None
    while True:
        runs, after = store.list_runs(_uid("st_ties"), limit=4, after_id=after)
        collected.extend(r.id for r in runs)
        if after is None:
            break
    assert collected == expected


def test_list_runs_scoped_to_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """``list_runs`` only returns runs for the requested task."""
    for rid in ("st_x", "st_y"):
        store.create(
            scheduled_task_id=_uid(rid),
            name=rid,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    store.create_run(
        run_id=_uid("sr_x"), scheduled_task_id=_uid("st_x"), status="scheduled", scheduled_at=1
    )
    store.create_run(
        run_id=_uid("sr_y"), scheduled_task_id=_uid("st_y"), status="scheduled", scheduled_at=1
    )
    assert [r.id for r in store.list_runs(_uid("st_x"))[0]] == [_uid("sr_x")]


def test_list_runs_empty_for_unknown_task(store: SqlAlchemyScheduledTaskStore) -> None:
    """A task with no runs (or an unknown id) yields an empty list and no cursor."""
    assert store.list_runs(_uid("st_none")) == ([], None)


def test_run_status_round_trips_as_string(store: SqlAlchemyScheduledTaskStore) -> None:
    """Every valid status name survives the string→int→string round trip.

    The entity exposes ``status`` as a string; the column stores an int code.
    The store translates at the boundary, so what goes in comes back out
    unchanged for every member of the closed set.
    """
    store.create(
        scheduled_task_id=_uid("st_rt"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    for i, name in enumerate(("scheduled", "running", "succeeded", "failed", "skipped")):
        run = store.create_run(
            run_id=_uid(f"sr_{i}"),
            scheduled_task_id=_uid("st_rt"),
            status=name,
            scheduled_at=i,
        )
        assert run.status == name
        assert isinstance(run.status, str)


def test_create_run_rejects_invalid_status_name(store: SqlAlchemyScheduledTaskStore) -> None:
    """An unknown status name is rejected by the codec (never reaches the DB)."""
    store.create(
        scheduled_task_id=_uid("st_bad"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    with pytest.raises(ValueError, match=r"scheduled_task_runs\.status"):
        store.create_run(
            run_id=_uid("sr_bad"),
            scheduled_task_id=_uid("st_bad"),
            status="bogus",
            scheduled_at=1,
        )


# ── update: sentinel / NULL-clear behaviour (Finding 1) ──────────────────────


def test_update_host_id_can_be_cleared_to_null(store: SqlAlchemyScheduledTaskStore) -> None:
    """Passing ``host_id=None`` explicitly clears the column to NULL (set→NULL)."""
    store.create(
        scheduled_task_id=_uid("st_clear_host"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        host_id=_uid("host_abc"),
    )
    updated = store.update(_uid("st_clear_host"), host_id=None)
    assert updated is not None
    assert updated.execution_target == "connected_host"
    assert updated.host_id is None
    fetched = store.get(_uid("st_clear_host"))
    assert fetched is not None
    assert fetched.host_id is None


def test_update_project_id_moves_and_clears(store: SqlAlchemyScheduledTaskStore) -> None:
    store.create(
        scheduled_task_id=_uid("st_project"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        project_id=_uid("proj_a"),
    )
    moved = store.update(_uid("st_project"), project_id=_uid("proj_b"))
    assert moved is not None and moved.project_id == _uid("proj_b")
    untouched = store.update(_uid("st_project"), name="renamed")
    assert untouched is not None and untouched.project_id == _uid("proj_b")
    store.update(_uid("st_project"), project_id=None)
    fetched = store.get(_uid("st_project"))
    assert fetched is not None and fetched.project_id is None


def test_clear_project_id_only_clears_the_expected_project(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    store.create(
        scheduled_task_id=_uid("st_clear_project"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        project_id=_uid("proj_new"),
    )
    # The task was moved off the stale project, so the conditional clear is a no-op.
    assert store.clear_project_id(_uid("st_clear_project"), _uid("proj_stale")) is False
    kept = store.get(_uid("st_clear_project"))
    assert kept is not None and kept.project_id == _uid("proj_new")

    assert store.clear_project_id(_uid("st_clear_project"), _uid("proj_new")) is True
    cleared = store.get(_uid("st_clear_project"))
    assert cleared is not None and cleared.project_id is None


def test_update_overrides_can_be_cleared_to_null(store: SqlAlchemyScheduledTaskStore) -> None:
    """Passing ``None`` for an override clears it to NULL (set→agent default).

    Covers the security-relevant case: a task launched with
    ``permission_mode="bypassPermissions"`` must be resettable to the agent
    default through the same edit-then-save path the dialog uses (control reset
    to Default → the API sends an explicit ``null``). Same for model/effort.
    """
    store.create(
        scheduled_task_id=_uid("st_clear_ovr"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        model_override="opus",
        reasoning_effort="high",
        permission_mode="bypassPermissions",
    )
    updated = store.update(
        _uid("st_clear_ovr"),
        model_override=None,
        reasoning_effort=None,
        permission_mode=None,
    )
    assert updated is not None
    assert updated.model_override is None
    assert updated.reasoning_effort is None
    assert updated.permission_mode is None
    fetched = store.get(_uid("st_clear_ovr"))
    assert fetched is not None
    assert fetched.permission_mode is None


def test_update_omitting_overrides_leaves_them_unchanged(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Omitting the override params does NOT clear them (sentinel = unchanged)."""
    store.create(
        scheduled_task_id=_uid("st_keep_ovr"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        model_override="opus",
        reasoning_effort="high",
        permission_mode="acceptEdits",
    )
    # Update name only — the overrides must be untouched.
    updated = store.update(_uid("st_keep_ovr"), name="renamed")
    assert updated is not None
    assert updated.model_override == "opus"
    assert updated.reasoning_effort == "high"
    assert updated.permission_mode == "acceptEdits"


def test_update_mcp_services_replaces_clears_and_keeps(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A tuple replaces the services, ``()`` clears them, and omission keeps them."""
    store.create(
        scheduled_task_id=_uid("st_mcp"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        mcp_services=("github",),
    )
    kept = store.update(_uid("st_mcp"), name="renamed")
    assert kept is not None
    assert kept.mcp_services == ("github",)
    replaced = store.update(_uid("st_mcp"), mcp_services=("slack", "linear"))
    assert replaced is not None
    assert replaced.mcp_services == ("slack", "linear")
    cleared = store.update(_uid("st_mcp"), mcp_services=())
    assert cleared is not None
    assert cleared.mcp_services == ()
    fetched = store.get(_uid("st_mcp"))
    assert fetched is not None
    assert fetched.mcp_services == ()


_ASK_POLICY = ScheduledTaskPolicy("ask", "omnigent.policies.builtins.safety.ask_on_os_tools")
_BLOCK_POLICY = ScheduledTaskPolicy(
    "no_deploy", "omnigent.policies.builtins.safety.block_skills", {"blocked": ["deploy"]}
)


def test_update_policies_replaces_clears_and_keeps(store: SqlAlchemyScheduledTaskStore) -> None:
    """A tuple replaces the policies, ``()`` clears them, and omission keeps them."""
    created = store.create(
        scheduled_task_id=_uid("st_policies"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        policies=(_ASK_POLICY, _BLOCK_POLICY),
    )
    assert created.policies == (_ASK_POLICY, _BLOCK_POLICY)
    kept = store.update(_uid("st_policies"), name="renamed")
    assert kept is not None
    assert kept.policies == (_ASK_POLICY, _BLOCK_POLICY)
    replaced = store.update(_uid("st_policies"), policies=(_BLOCK_POLICY,))
    assert replaced is not None
    assert replaced.policies == (_BLOCK_POLICY,)
    cleared = store.update(_uid("st_policies"), policies=())
    assert cleared is not None
    assert cleared.policies == ()
    fetched = store.get(_uid("st_policies"))
    assert fetched is not None
    assert fetched.policies == ()


def test_policies_too_large_for_the_column_are_rejected_on_every_write(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The column caps the compressed value, so the store checks that size."""
    # Random text does not compress, so this stays over the 8,191-byte cap.
    noise = "".join(random.Random(0).choices("0123456789abcdef", k=24_000))
    too_large = (
        ScheduledTaskPolicy(
            "big", "omnigent.policies.builtins.cel.cel_policy", {"expression": noise}
        ),
    )
    common = {
        "name": "n",
        "prompt": "p",
        "rrule": "FREQ=MINUTELY",
        "user_id": "u",
        "agent_id": _uid("ag"),
        "timezone": "UTC",
    }
    # Repeated text fits the column once compressed, and would expand on every read.
    compressible = (
        ScheduledTaskPolicy(
            "big", "omnigent.policies.builtins.cel.cel_policy", {"expression": "a" * 100_000}
        ),
    )
    store.create(scheduled_task_id=_uid("st_policies_fit"), policies=(_ASK_POLICY,), **common)
    for oversized in (too_large, compressible):
        with pytest.raises(OmnigentError, match="policies are too large"):
            store.create(scheduled_task_id=_uid("st_policies_big"), policies=oversized, **common)
        assert store.get(_uid("st_policies_big")) is None
        with pytest.raises(OmnigentError, match="policies are too large"):
            store.update(_uid("st_policies_fit"), policies=oversized)
    kept = store.get(_uid("st_policies_fit"))
    assert kept is not None
    assert kept.policies == (_ASK_POLICY,)


def test_mcp_services_longer_than_the_column_are_rejected_on_every_write(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """SQLite does not enforce VARCHAR widths, so the store checks the encoded length."""
    fits = ("x" * 4092,)  # JSON-encodes to exactly 4,096 characters
    too_long = ("x" * 4093,)
    common = {
        "name": "n",
        "prompt": "p",
        "rrule": "FREQ=MINUTELY",
        "user_id": "u",
        "agent_id": _uid("ag"),
        "timezone": "UTC",
    }
    created = store.create(scheduled_task_id=_uid("st_mcp_fit"), mcp_services=fits, **common)
    assert created.mcp_services == fits
    with pytest.raises(OmnigentError, match="Too many MCP services"):
        store.create(scheduled_task_id=_uid("st_mcp_long"), mcp_services=too_long, **common)
    assert store.get(_uid("st_mcp_long")) is None
    with pytest.raises(OmnigentError, match="Too many MCP services"):
        store.update(_uid("st_mcp_fit"), mcp_services=too_long)
    kept = store.get(_uid("st_mcp_fit"))
    assert kept is not None
    assert kept.mcp_services == fits


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"agent_id": _uid("ag_b")}, {"mcp_services": ("github",)}),
        ({"mcp_services": ("github",)}, {"agent_id": _uid("ag_b")}),
    ],
    ids=["agent-then-services", "services-then-agent"],
)
def test_update_from_a_stale_snapshot_conflicts_on_agent_or_mcp_changes(
    store: SqlAlchemyScheduledTaskStore, first: dict[str, Any], second: dict[str, Any]
) -> None:
    """Services are validated against an agent, so neither may change under the other."""
    snapshot = _session_task(store, "st_stale_mcp")
    applied = store.update(snapshot.id, expected_schedule=snapshot, **first)
    assert applied is not None

    with pytest.raises(OmnigentError, match="Reload and try again") as raised:
        store.update(snapshot.id, expected_schedule=snapshot, **second)

    assert raised.value.code == ErrorCode.CONFLICT
    saved = store.get(snapshot.id)
    assert saved is not None
    assert (saved.agent_id, saved.mcp_services) == (applied.agent_id, applied.mcp_services)


@pytest.mark.parametrize(
    "change",
    [
        {"rrule": "FREQ=MINUTELY;INTERVAL=10"},
        {"session_mode": "continue"},
        {"execution_target": "managed_sandbox"},
    ],
    ids=["recurrence", "session-mode", "execution-target"],
)
def test_update_from_a_stale_snapshot_conflicts_on_schedule_changes(
    store: SqlAlchemyScheduledTaskStore, change: dict[str, Any]
) -> None:
    """A write checked against an older recurrence, session mode or target is refused."""
    snapshot = _session_task(store, "st_stale_schedule")
    assert store.update(snapshot.id, expected_schedule=snapshot, **change) is not None

    with pytest.raises(OmnigentError, match="Reload and try again") as raised:
        store.update(snapshot.id, expected_schedule=snapshot, name="Renamed")

    assert raised.value.code == ErrorCode.CONFLICT
    saved = store.get(snapshot.id)
    assert saved is not None
    assert saved.name == snapshot.name


def test_a_stale_snapshot_conflicts_when_the_permission_mode_changed(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A write that resends a mode a person has since cleared must not write it back."""
    snapshot = _session_task(store, "st_stale_mode", permission_mode="bypassPermissions")
    # Unchanged since the snapshot, so an update that checks it still applies.
    assert store.update(snapshot.id, expected_schedule=snapshot, name="Renamed") is not None
    store.update(snapshot.id, permission_mode=None)

    with pytest.raises(OmnigentError, match="Reload and try again") as raised:
        store.update(
            snapshot.id,
            expected_schedule=snapshot,
            permission_mode="bypassPermissions",
        )

    assert raised.value.code == ErrorCode.CONFLICT
    saved = store.get(snapshot.id)
    assert saved is not None and saved.permission_mode is None


def test_update_guard_sees_the_locked_task_and_a_refusal_saves_nothing(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _session_task(store, "st_guard", workspace="/repo")
    seen: list[Any] = []

    def refuse(locked: Any) -> None:
        seen.append(locked)
        raise OmnigentError("refused", code=ErrorCode.FORBIDDEN)

    with pytest.raises(OmnigentError, match="refused"):
        store.update(task.id, name="renamed", workspace="/elsewhere", guard=refuse)

    assert [(locked.id, locked.workspace) for locked in seen] == [(task.id, "/repo")]
    saved = store.get(task.id)
    assert saved is not None
    assert (saved.name, saved.workspace, saved.updated_at) == (
        task.name,
        task.workspace,
        task.updated_at,
    )
    # A guard that returns lets the update through.
    applied = store.update(task.id, workspace="/elsewhere", guard=seen.append)
    assert applied is not None and applied.workspace == "/elsewhere"


def test_update_last_run_conversation_id_can_be_cleared_to_null(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Passing ``last_run_conversation_id=None`` explicitly nulls the column."""
    store.create(
        scheduled_task_id=_uid("st_clear_conv"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.update(_uid("st_clear_conv"), last_run_conversation_id=_uid("conv_abc"))
    updated = store.update(_uid("st_clear_conv"), last_run_conversation_id=None)
    assert updated is not None
    assert updated.last_run_conversation_id is None
    fetched = store.get(_uid("st_clear_conv"))
    assert fetched is not None
    assert fetched.last_run_conversation_id is None


def test_update_omitting_nullable_param_leaves_field_unchanged(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Omitting ``host_id`` / ``last_run_conversation_id`` does NOT change them."""
    store.create(
        scheduled_task_id=_uid("st_omit"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        host_id=_uid("host_keep"),
    )
    store.update(_uid("st_omit"), last_run_conversation_id=_uid("conv_keep"))
    # Update name only — host_id and last_run_conversation_id must be untouched.
    updated = store.update(_uid("st_omit"), name="new_name")
    assert updated is not None
    assert updated.host_id == _uid("host_keep")
    assert updated.last_run_conversation_id == _uid("conv_keep")


def test_update_clearing_already_null_field_is_noop_for_updated_at(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Clearing a field that is already NULL does not stamp ``updated_at``."""
    store.create(
        scheduled_task_id=_uid("st_null_noop"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    # host_id starts NULL; passing None should be a no-op (no updated_at).
    result = store.update(_uid("st_null_noop"), host_id=None)
    assert result is not None
    assert result.updated_at is None


# ── delete: cascade cleanup of runs (Finding 2) ──────────────────────────────


def test_delete_also_removes_associated_runs(store: SqlAlchemyScheduledTaskStore) -> None:
    """Deleting a task removes all of its runs."""
    store.create(
        scheduled_task_id=_uid("st_del_runs"),
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    store.create_run(
        run_id=_uid("sr_del_1"),
        scheduled_task_id=_uid("st_del_runs"),
        status="succeeded",
        scheduled_at=1,
    )
    store.create_run(
        run_id=_uid("sr_del_2"),
        scheduled_task_id=_uid("st_del_runs"),
        status="failed",
        scheduled_at=2,
    )
    assert len(store.list_runs(_uid("st_del_runs"))[0]) == 2
    store.delete(_uid("st_del_runs"))
    assert store.list_runs(_uid("st_del_runs")) == ([], None)


def test_delete_does_not_remove_other_tasks_runs(store: SqlAlchemyScheduledTaskStore) -> None:
    """Deleting task A must not affect task B's runs."""
    for tid in ("st_a_scope", "st_b_scope"):
        store.create(
            scheduled_task_id=_uid(tid),
            name=tid,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid(f"sr_{tid}"),
            scheduled_task_id=_uid(tid),
            status="scheduled",
            scheduled_at=1,
        )
    store.delete(_uid("st_a_scope"))
    assert store.list_runs(_uid("st_a_scope")) == ([], None)
    remaining, _ = store.list_runs(_uid("st_b_scope"))
    assert len(remaining) == 1
    assert remaining[0].id == _uid("sr_st_b_scope")


# ── update_run (terminal transition + idempotency) ───────────────────────────


def _seed_running_run(store: SqlAlchemyScheduledTaskStore, seed: str) -> str:
    """Create a task + a ``running`` run for it; return the run id."""
    store.create(
        scheduled_task_id=_uid(f"task_{seed}"),
        name=seed,
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    run_id = _uid(f"run_{seed}")
    store.create_run(
        run_id=run_id,
        scheduled_task_id=_uid(f"task_{seed}"),
        status="running",
        scheduled_at=100,
        conversation_id=_uid(f"conv_{seed}"),
        fired_at=101,
    )
    return run_id


def test_update_run_transitions_running_to_succeeded(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update_run`` flips a ``running`` run to ``succeeded`` with finished_at."""
    run_id = _seed_running_run(store, "ok")
    updated = store.update_run(run_id, status="succeeded", finished_at=202)
    assert updated is not None
    assert updated.status == "succeeded"
    assert updated.finished_at == 202
    assert updated.error is None and updated.error_code is None


def test_update_run_transitions_running_to_failed_with_code(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update_run`` flips a ``running`` run to ``failed`` carrying error detail."""
    run_id = _seed_running_run(store, "bad")
    updated = store.update_run(
        run_id, status="failed", finished_at=303, error="boom", error_code="incomplete"
    )
    assert updated is not None
    assert updated.status == "failed"
    assert updated.finished_at == 303
    assert updated.error == "boom"
    assert updated.error_code == "incomplete"


def test_update_run_is_idempotent_on_already_terminal(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A second ``update_run`` on an already-terminal run is a no-op (returns None).

    The conditional ``WHERE status = running`` guard means a run advanced to a
    terminal state — by a prior sweep or a fire-time write — is never
    clobbered, and two concurrent sweeps cannot double-transition it.
    """
    run_id = _seed_running_run(store, "once")
    first = store.update_run(run_id, status="succeeded", finished_at=202)
    assert first is not None and first.status == "succeeded"
    # Second attempt (e.g. a racing sweep) must not overwrite it.
    second = store.update_run(run_id, status="failed", finished_at=999, error_code="incomplete")
    assert second is None
    # State is unchanged from the first transition.
    run = store.list_runs(_uid("task_once"))[0][0]
    assert run.status == "succeeded"
    assert run.finished_at == 202
    assert run.error_code is None


def test_update_run_unknown_run_returns_none(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """``update_run`` on a missing run id returns ``None``."""
    assert store.update_run(_uid("nope"), status="succeeded", finished_at=1) is None


# ── list_stale_running_runs_for_tasks (lazy-on-read LIST backstop source) ──────────


def test_list_stale_running_runs_for_tasks_filters_status_and_tasks(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Returns only ``running`` runs, and only for the requested tasks.

    Powers the LIST endpoint's lazy stale backstop: the route passes the
    owner's task ids and gets back their still-``running`` runs to age-check.
    """
    for seed in ("a", "b"):
        store.create(
            scheduled_task_id=_uid(f"task_{seed}"),
            name=seed,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    # task_a: one running + one terminal run.
    store.create_run(
        run_id=_uid("run_a_running"),
        scheduled_task_id=_uid("task_a"),
        status="running",
        scheduled_at=100,
    )
    store.create_run(
        run_id=_uid("run_a_done"),
        scheduled_task_id=_uid("task_a"),
        status="succeeded",
        scheduled_at=90,
        finished_at=95,
    )
    # task_b: one running run.
    store.create_run(
        run_id=_uid("run_b_running"),
        scheduled_task_id=_uid("task_b"),
        status="running",
        scheduled_at=200,
    )

    # 499 ids that sort first put the two tasks on either side of the 500-id batch boundary.
    task_ids = [_uid("task_a"), _uid("task_b"), *(f"{i:032x}" for i in range(499))]
    with recorded_statements(engines=[store._engine]) as statements:
        got = store.list_stale_running_runs_for_tasks(task_ids)
        latest = store.list_latest_run_status_for_tasks(task_ids)
    ids = {r.id for r in got}
    assert ids == {_uid("run_a_running"), _uid("run_b_running")}  # terminal excluded
    # Ordered scheduled_at DESC (run_b scheduled_at=200 > run_a=100).
    assert got[0].id == _uid("run_b_running")
    assert latest == {_uid("task_a"): "running", _uid("task_b"): "running"}
    # Each lookup puts at most 500 ids in one IN list.
    assert len([sql for sql in statements if "scheduled_task_runs" in sql]) == 4


def test_list_stale_running_runs_for_tasks_reads_at_most_one_page(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exclude live runs and stop querying once one page of stale runs is full."""
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: 100_000)
    monkeypatch.setattr(sqlalchemy_store, "_RUNNING_RUN_PAGE_SIZE", 2)
    monkeypatch.setattr(sqlalchemy_store, "_TASK_ID_BATCH_SIZE", 1)
    task_a, task_b, task_c = sorted(_uid(f"task_{seed}") for seed in ("a", "b", "c"))
    for task_id in (task_a, task_b, task_c):
        store.create(
            scheduled_task_id=task_id,
            name="task",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    runs = ((task_a, 100_000), (task_a, 1), (task_b, 2), (task_b, 3), (task_c, 4))
    for index, (task_id, scheduled_at) in enumerate(runs):
        store.create_run(
            run_id=_uid(f"run_{index}"),
            scheduled_task_id=task_id,
            status="running",
            scheduled_at=scheduled_at,
        )

    with recorded_statements(engines=[store._engine]) as statements:
        got = store.list_stale_running_runs_for_tasks([task_a, task_b, task_c])
    assert len(got) == 2
    assert all(run.status == "running" for run in got)
    assert _uid("run_0") not in {run.id for run in got}
    assert [run.scheduled_at for run in got] == sorted(
        (run.scheduled_at for run in got), reverse=True
    )
    assert len([sql for sql in statements if "scheduled_task_runs" in sql]) == 2


def test_list_stale_running_runs_for_tasks_empty_ids_returns_empty(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An empty task-id list short-circuits to an empty result (no query)."""
    assert store.list_stale_running_runs_for_tasks([]) == []


def test_list_stale_running_runs_for_tasks_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task's running run is invisible from another workspace."""
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("task_w11"),
            name="w11",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="a",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("run_w11"),
            scheduled_task_id=_uid("task_w11"),
            status="running",
            scheduled_at=100,
        )
    # Default workspace cannot see the workspace-11 run.
    assert store.list_stale_running_runs_for_tasks([_uid("task_w11")]) == []
    with workspace_scope(11):
        got = store.list_stale_running_runs_for_tasks([_uid("task_w11")])
        assert [r.id for r in got] == [_uid("run_w11")]


# ── list_latest_run_status_for_tasks (Tasks-list completion badge source) ─────


def test_list_latest_run_status_for_tasks_returns_most_recent_status(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Returns each task's single most-recent run status by scheduled_at DESC.

    Powers the Tasks-list completion badge in one query. A task with a
    terminal run followed by a newer run reports the NEWER run's status (so a
    run-now firing becomes the badge as soon as it is recorded).
    """
    for seed in ("a", "b"):
        store.create(
            scheduled_task_id=_uid(f"lst_{seed}"),
            name=seed,
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="u",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
    # task_a: an older succeeded run, then a newer failed run — failed wins.
    store.create_run(
        run_id=_uid("lst_a_old"),
        scheduled_task_id=_uid("lst_a"),
        status="succeeded",
        scheduled_at=100,
        finished_at=105,
    )
    store.create_run(
        run_id=_uid("lst_a_new"),
        scheduled_task_id=_uid("lst_a"),
        status="failed",
        scheduled_at=200,
        finished_at=205,
    )
    # task_b: a single running run.
    store.create_run(
        run_id=_uid("lst_b_run"),
        scheduled_task_id=_uid("lst_b"),
        status="running",
        scheduled_at=150,
    )

    got = store.list_latest_run_status_for_tasks([_uid("lst_a"), _uid("lst_b")])
    assert got == {_uid("lst_a"): "failed", _uid("lst_b"): "running"}


def test_list_latest_run_status_tiebreaks_on_id_desc(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Two runs at the SAME scheduled_at break the tie on id DESC.

    Mirrors ``list_runs``' compound ``(scheduled_at DESC, id DESC)`` order so the
    reported status matches the run that heads that task's history.
    """
    store.create(
        scheduled_task_id=_uid("lst_tie"),
        name="tie",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    # Same scheduled_at; the store orders id DESC, so whichever id sorts higher
    # is "latest". Compute that deterministically and assert its status wins.
    low_id, high_id = sorted([_uid("tie_x"), _uid("tie_y")])
    store.create_run(
        run_id=low_id,
        scheduled_task_id=_uid("lst_tie"),
        status="succeeded",
        scheduled_at=300,
        finished_at=305,
    )
    store.create_run(
        run_id=high_id,
        scheduled_task_id=_uid("lst_tie"),
        status="skipped",
        scheduled_at=300,
    )
    got = store.list_latest_run_status_for_tasks([_uid("lst_tie")])
    assert got == {_uid("lst_tie"): "skipped"}


def test_list_latest_run_status_omits_tasks_with_no_runs(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task that has never run is absent from the map (badge → never run)."""
    store.create(
        scheduled_task_id=_uid("lst_norun"),
        name="norun",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    assert store.list_latest_run_status_for_tasks([_uid("lst_norun")]) == {}


def test_list_latest_run_status_empty_ids_returns_empty(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An empty task-id list short-circuits to an empty map (no query)."""
    assert store.list_latest_run_status_for_tasks([]) == {}


def test_list_latest_run_status_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A task's runs are invisible to the latest-status query from another workspace."""
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("lst_w11"),
            name="w11",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="a",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("lst_w11_run"),
            scheduled_task_id=_uid("lst_w11"),
            status="succeeded",
            scheduled_at=100,
            finished_at=105,
        )
    assert store.list_latest_run_status_for_tasks([_uid("lst_w11")]) == {}
    with workspace_scope(11):
        assert store.list_latest_run_status_for_tasks([_uid("lst_w11")]) == {
            _uid("lst_w11"): "succeeded"
        }


def test_list_latest_run_status_work_stays_flat_as_run_history_grows(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Each task's lookup seeks its newest run on the history index, however many it has."""
    from sqlalchemy import event, insert

    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.db.enum_codecs import encode_scheduled_task_run_status

    task = _session_task(store, "lst_history")
    # A second task keeps the lookup correlated; MySQL folds a single-id lookup to a constant.
    idle = _session_task(store, "lst_history_idle")
    store.create_run(
        run_id=_uid("lst_history_latest"),
        scheduled_task_id=task.id,
        status="failed",
        scheduled_at=10_000,
        error_code="host_offline",
    )

    def measure() -> tuple[int, str]:
        """The lookup's SQLite VM steps and query plan, or MySQL's analyzed plan."""
        queries = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            if "scheduled_task_runs" in statement:
                queries.append((statement, parameters))

        event.listen(store._engine, "before_cursor_execute", capture)
        try:
            # The error code comes from the same statement as the status.
            assert store.list_latest_runs_for_tasks([task.id, idle.id]) == {
                task.id: LatestRunSummary(status="failed", error_code="host_offline")
            }
        finally:
            event.remove(store._engine, "before_cursor_execute", capture)
        [(statement, parameters)] = queries
        if store._engine.dialect.name == "mysql":
            with store._engine.connect() as connection:
                return 0, connection.exec_driver_sql(
                    "EXPLAIN ANALYZE " + statement, parameters
                ).scalar_one()
        if store._engine.dialect.name != "sqlite":
            return 0, ""
        steps = 0

        def count_step() -> int:
            nonlocal steps
            steps += 1
            return 0

        with store._engine.connect() as connection:
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
            # Warm up first, so loading the schema on a new connection is not counted.
            connection.exec_driver_sql(statement, parameters).all()
            driver = connection.connection.driver_connection
            driver.set_progress_handler(count_step, 1)
            try:
                connection.exec_driver_sql(statement, parameters).all()
            finally:
                driver.set_progress_handler(None, 1)
        return steps, plan

    short_history_steps, _ = measure()
    with store._engine.begin() as connection:
        connection.execute(
            insert(SqlScheduledTaskRun),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "id": _uid(f"lst_history_{index}"),
                    "scheduled_task_id": task.id,
                    "status": encode_scheduled_task_run_status("succeeded"),
                    "scheduled_at": index,
                }
                for index in range(500)
            ],
        )
    long_history_steps, plan = measure()
    assert long_history_steps == short_history_steps
    if store._engine.dialect.name == "mysql":
        # Each task's lookup reads back from its newest run, not its sorted history.
        assert "ix_scheduled_task_runs_scheduled_task_id" in plan and "Sort:" not in plan, plan
        examined = re.findall(r"Index lookup on scheduled_task_runs .*?rows=([\d.]+) loops", plan)
        assert examined and max(map(float, examined)) <= 1, plan
    elif plan:
        assert "ix_scheduled_task_runs_scheduled_task_id" in plan
        assert "SCAN scheduled_task_runs" not in plan and "TEMP B-TREE" not in plan


# ── has_active_run (workers of a live automation run) ─────────────────────────


@pytest.mark.parametrize("status", ["starting", "running"])
def test_has_active_run_counts_starting_and_running(
    store: SqlAlchemyScheduledTaskStore, status: str
) -> None:
    """A claimed run records its session while still starting, before the prompt is sent."""
    _seed_running_run(store, "active_other")
    store.create_run(
        run_id=_uid(f"run_active_{status}"),
        scheduled_task_id=_uid("task_active_other"),
        status=status,
        scheduled_at=200,
        conversation_id=_uid(f"conv_active_{status}"),
    )
    assert store.has_active_run(_uid("task_active_other"), _uid(f"conv_active_{status}"))


def test_has_active_run_false_once_finished_or_for_another_task(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Only this task's live run counts, not a finished one or another task's."""
    run_id = _seed_running_run(store, "active_fin")
    _seed_running_run(store, "active_peer")
    assert store.has_active_run(_uid("task_active_fin"), _uid("conv_active_fin"))
    assert not store.has_active_run(_uid("task_active_peer"), _uid("conv_active_fin"))
    assert not store.has_active_run(_uid("task_active_fin"), _uid("conv_absent"))
    store.update_run(run_id, status="succeeded", finished_at=202)
    assert not store.has_active_run(_uid("task_active_fin"), _uid("conv_active_fin"))


# ── get_running_run_by_conversation (event-hook reverse lookup) ───────────────


def test_get_running_run_by_conversation_returns_running_run(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The reverse lookup finds the ``running`` run for a conversation."""
    run_id = _seed_running_run(store, "hook")
    found = store.get_running_run_by_conversation(_uid("conv_hook"))
    assert found is not None
    assert found.id == run_id
    assert found.status == "running"


def test_get_running_run_by_conversation_none_when_terminal(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Once the run is terminal the reverse lookup returns ``None`` (hook no-op).

    This is what makes the event hook idempotent: a second terminal edge finds
    no ``running`` run to transition.
    """
    run_id = _seed_running_run(store, "term")
    store.update_run(run_id, status="succeeded", finished_at=202)
    assert store.get_running_run_by_conversation(_uid("conv_term")) is None


def test_get_running_run_by_conversation_none_for_unknown_conversation(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """An interactive (non-scheduled) conversation has no run → ``None``."""
    assert store.get_running_run_by_conversation(_uid("conv_absent")) is None


def test_get_running_run_by_conversation_is_workspace_scoped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """The lookup filters on the current workspace, like every other store read.

    A run seeded in workspace 11 is invisible from the default workspace and
    visible only inside its own ``workspace_scope`` — the property the event
    hook relies on to write to the fired run's workspace.
    """
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("task_ws"),
            name="ws",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="a",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("run_ws"),
            scheduled_task_id=_uid("task_ws"),
            status="running",
            scheduled_at=100,
            conversation_id=_uid("conv_ws"),
        )
    # Default workspace cannot see the workspace-11 run.
    assert store.get_running_run_by_conversation(_uid("conv_ws")) is None
    # Inside its own scope it resolves.
    with workspace_scope(11):
        found = store.get_running_run_by_conversation(_uid("conv_ws"))
        assert found is not None and found.id == _uid("run_ws")


@pytest.mark.parametrize(("status", "starting"), [("starting", True), ("running", False)])
def test_has_starting_run_for_conversation_finds_only_its_unsettled_startup(
    store: SqlAlchemyScheduledTaskStore, status: str, starting: bool
) -> None:
    with workspace_scope(11):
        store.create(
            scheduled_task_id=_uid("task_startup"),
            name="startup",
            prompt="p",
            rrule="FREQ=MINUTELY",
            user_id="a",
            agent_id=_uid("ag"),
            timezone="UTC",
        )
        store.create_run(
            run_id=_uid("run_startup"),
            scheduled_task_id=_uid("task_startup"),
            status=status,
            scheduled_at=100,
            conversation_id=_uid("conv_startup"),
        )
        assert store.has_starting_run_for_conversation(_uid("conv_startup")) is starting
        assert store.has_starting_run_for_conversation(_uid("conv_other")) is False
    assert store.has_starting_run_for_conversation(_uid("conv_startup")) is False


def _due_task(store: SqlAlchemyScheduledTaskStore, seed: str = "dispatch"):
    store.configure_dispatch(True)
    task = store.create(
        _uid(seed),
        seed,
        "prompt",
        "FREQ=HOURLY",
        None,
        _uid("agent"),
        "UTC",
        host_id=_uid("host"),
    )
    # Discovery and claiming consume DB snapshots (Uuid16 normalizes UUIDs on read).
    return store.get(task.id)


def test_dispatch_claim_is_atomic_across_replicas(store: SqlAlchemyScheduledTaskStore) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    task = _due_task(store)
    assert task is not None and task.next_run_at is not None
    barrier = Barrier(2)

    def claim():
        replica = SqlAlchemyScheduledTaskStore(store.storage_location)
        barrier.wait(timeout=10)
        return replica.claim_scheduled_run(
            task,
            now=task.next_run_at,
            next_run_at=task.next_run_at + 3600,
            host_id=task.host_id,
            lease_seconds=120,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    runs = [run for run in results if run is not None]
    assert len(runs) == 1
    run = runs[0]
    assert run.status == "starting"
    assert run.trigger_key == f"schedule:{task.next_run_at}"
    assert run.host_id == task.host_id
    assert run.lease_expires_at == task.next_run_at + 120
    assert store.get(task.id).next_run_at == task.next_run_at + 3600
    assert store.list_runs(task.id)[0] == [run]
    assert store.list_latest_run_status_for_tasks([task.id]) == {task.id: "starting"}


@pytest.mark.parametrize(
    "edit", [{"prompt": "new"}, {"host_id": _uid("new-host")}, {"state": "paused"}]
)
def test_dispatch_rejects_edited_snapshot(store: SqlAlchemyScheduledTaskStore, edit: dict) -> None:
    task = _due_task(store)
    updated = store.update(task.id, **edit)
    assert (
        store.claim_scheduled_run(
            task,
            now=task.next_run_at,
            next_run_at=task.next_run_at + 3600,
            host_id=task.host_id,
            lease_seconds=120,
        )
        is None
    )
    assert not store.skip_scheduled_occurrence(
        task, now=task.next_run_at, next_run_at=task.next_run_at + 3600
    )
    assert store.get(task.id) == updated
    assert store.list_runs(task.id)[0] == []


@pytest.mark.parametrize("duplicate_occurrence", [False, True])
def test_dispatch_insert_failure_rolls_back_schedule(
    store: SqlAlchemyScheduledTaskStore, duplicate_occurrence: bool
) -> None:
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError, StatementError

    from omnigent.db.db_models import SqlScheduledTaskRun

    def insert_duplicate(mapper, connection, run):
        connection.execute(
            SqlScheduledTaskRun.__table__.insert().values(
                workspace_id=run.workspace_id,
                id=_uid("conflicting_run"),
                scheduled_task_id=run.scheduled_task_id,
                scheduled_at=run.scheduled_at,
                status=run.status,
                trigger_key=run.trigger_key,
            )
        )

    task = _due_task(store)
    if duplicate_occurrence:
        event.listen(SqlScheduledTaskRun, "before_insert", insert_duplicate)
    try:
        with pytest.raises(IntegrityError if duplicate_occurrence else StatementError):
            store.claim_scheduled_run(
                task,
                now=task.next_run_at,
                next_run_at=task.next_run_at + 3600,
                host_id=task.host_id if duplicate_occurrence else "not-a-uuid",
                lease_seconds=120,
            )
    finally:
        if duplicate_occurrence:
            event.remove(SqlScheduledTaskRun, "before_insert", insert_duplicate)
    assert store.get(task.id) == task
    assert store.list_runs(task.id)[0] == []


def test_dispatch_pagination_with_equal_times(store: SqlAlchemyScheduledTaskStore) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    tasks = []
    for workspace in (31, 32, 33):
        with workspace_scope(workspace):
            for seed in ("first", "second"):
                tasks.append(_due_task(store, seed))
    cutoff = max(task.next_run_at for task in tasks)
    with store._session_immediate("test_equal_due_times") as session:
        session.execute(update(SqlScheduledTask).values(next_run_at=cutoff))
    seen = []
    cursor = None
    while page := store.list_due_tasks(cutoff, after=cursor, limit=1):
        task = page[0]
        seen.append((task.workspace_id, task.id))
        cursor = (task.next_run_at, task.workspace_id, task.id)
    assert seen == sorted((task.workspace_id, task.id) for task in tasks)


def test_dispatch_mutations_require_workspace_scope(store: SqlAlchemyScheduledTaskStore) -> None:
    with workspace_scope(31):
        task = _due_task(store)
    now = task.next_run_at
    assert (
        store.claim_scheduled_run(
            task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
        )
        is None
    )
    assert not store.skip_scheduled_occurrence(task, now=now, next_run_at=now + 3600)
    with workspace_scope(task.workspace_id):
        run = store.claim_scheduled_run(
            task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
        )
    assert store.renew_starting_run(run.id, now=lambda: now + 30, lease_seconds=120) is None
    assert store.transition_starting_run(run, now=lambda: now + 30, status="failed") is None


def test_skipping_an_occurrence_advances_the_schedule_without_a_run(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from dataclasses import replace

    task = _due_task(store)
    now = task.next_run_at
    with pytest.raises(ValueError, match="later than now"):
        store.skip_scheduled_occurrence(task, now=now, next_run_at=now)
    # Nothing to skip before the occurrence is due, or once the task isn't active.
    assert store.skip_scheduled_occurrence(task, now=now - 1, next_run_at=now + 3600) is False
    paused = replace(task, state="paused")
    assert store.skip_scheduled_occurrence(paused, now=now, next_run_at=now + 3600) is False
    assert store.skip_scheduled_occurrence(task, now=now, next_run_at=now + 3600) is True
    assert store.get(task.id).next_run_at == now + 3600
    assert store.list_runs(task.id)[0] == []
    # The listed snapshot is now stale, so neither a second skip nor a claim of it acts.
    assert store.skip_scheduled_occurrence(task, now=now, next_run_at=now + 7200) is False
    claimed = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 7200, host_id=task.host_id, lease_seconds=120
    )
    assert claimed is None
    assert store.get(task.id).next_run_at == now + 3600
    assert store.list_runs(task.id)[0] == []


@pytest.mark.parametrize(
    ("now", "poll_in"),
    [
        (1_800_000_000 + 30 * 60, 120),
        # The hourly schedule's next occurrence is sooner than two minutes out, so it wins.
        (1_800_000_000 + 3600 - 30, 30),
    ],
    ids=["half-past", "just-before-the-hour"],
)
def test_an_edit_that_changes_trigger_status_moves_the_next_poll(
    store: SqlAlchemyScheduledTaskStore,
    monkeypatch: pytest.MonkeyPatch,
    now: int,
    poll_in: int,
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: now)
    trigger_prompt = "This automation watches Slack and starts one Omnigent session per message."
    store.configure_dispatch(True)
    store.configure_trigger_polling(120)
    task = store.create(
        _uid("trigger"),
        "trigger",
        trigger_prompt,
        "FREQ=HOURLY",
        None,
        _uid("agent"),
        "UTC",
        host_id=_uid("host"),
        session_mode="continue",
    )
    assert task.next_run_at == now + poll_in
    # Without its opening sentence, the task follows its hourly schedule again.
    plain = store.update(task.id, prompt="Check the channel.")
    assert plain.next_run_at == next_scheduled_time(plain, now)
    trigger = store.update(task.id, prompt=trigger_prompt)
    assert trigger.next_run_at == now + poll_in
    # Starting a new session each run also makes it an ordinary automation.
    plain = store.update(task.id, session_mode="new")
    assert plain.next_run_at == next_scheduled_time(plain, now)
    trigger = store.update(task.id, session_mode="continue")
    assert trigger.next_run_at == now + poll_in


def test_startup_lease_renewal_expiry_and_conditional_reconciliation(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _due_task(store)
    now = task.next_run_at
    run = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
    )
    renewed = store.renew_starting_run(run.id, now=lambda: now + 30, lease_seconds=120)
    assert renewed.lease_expires_at == now + 150
    assert store.transition_starting_run(run, now=lambda: now + 31, status="failed") is None
    assert store.list_expired_starting_runs(now + 120) == []
    assert store.list_expired_starting_runs(now + 150) == [renewed]
    assert store.renew_starting_run(run.id, now=lambda: now + 150, lease_seconds=120) == renewed
    assert store.transition_starting_run(renewed, now=lambda: now + 150, status="running") is None
    # A reconciler that established prompt delivery preserves the running session.
    running = store.transition_starting_run(
        renewed,
        now=lambda: now + 150,
        status="running",
        expired=True,
        conversation_id=_uid("session"),
    )
    assert running.status == "running"
    assert running.lease_expires_at is None
    assert store.list_expired_starting_runs(now + 300) == []
    assert store.renew_starting_run(run.id, now=lambda: now + 300, lease_seconds=120) == running
    assert (
        store.transition_starting_run(
            renewed, now=lambda: now + 300, status="failed", expired=True
        )
        is None
    )


def test_recovery_records_a_session_that_already_finished(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _due_task(store)
    now = task.next_run_at
    run = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
    )
    # Only recovery can tell that a session finished before startup was recorded.
    with pytest.raises(ValueError, match="An executor records 'succeeded'"):
        store.transition_starting_run(run, now=lambda: now + 30, status="succeeded")
    succeeded = store.transition_starting_run(
        run, now=lambda: now + 120, status="succeeded", expired=True
    )
    assert succeeded.status == "succeeded"
    assert succeeded.finished_at == now + 120
    assert succeeded.lease_expires_at is None
    assert store.list_expired_starting_runs(now + 300) == []


def test_run_now_requests_wait_as_pending_runs_until_claimed(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _due_task(store)
    paused = store.update(task.id, state="paused")
    now = task.created_at + 10
    first, second = (
        store.request_manual_run(paused, now=now, trigger_key=key, host_id=paused.host_id)
        for key in ("manual:first", "manual:second")
    )
    assert (first.status, first.fired_at, first.lease_expires_at) == ("scheduled", None, None)
    assert (first.trigger_key, first.host_id) == ("manual:first", paused.host_id)
    page = store.list_pending_runs(limit=1)
    rest = store.list_pending_runs(after=(page[0].workspace_id, page[0].id))
    assert sorted(run.id for run in [*page, *rest]) == sorted([first.id, second.id])

    # Run now is a manual override, so a paused task still starts.
    claimed_task, claimed = store.claim_pending_run(first, now=now + 5, lease_seconds=120)
    assert (claimed_task.id, claimed_task.state) == (task.id, "paused")
    assert (claimed.status, claimed.fired_at, claimed.lease_expires_at) == (
        "starting",
        now + 5,
        now + 125,
    )
    assert store.claim_pending_run(first, now=now + 6, lease_seconds=120) is None
    assert [run.id for run in store.list_pending_runs()] == [second.id]
    assert store.list_expired_starting_runs(now + 125) == [claimed]


@pytest.mark.parametrize(
    "pause",
    [
        lambda store, task: store.update(task.id, state="paused"),
        lambda store, task: store.pause_invalid_schedule(store.get(task.id)),
    ],
    ids=["paused", "paused_for_an_invalid_schedule"],
)
def test_pausing_skips_run_now_requests_still_waiting(
    store: SqlAlchemyScheduledTaskStore, pause: Callable[..., Any], monkeypatch
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTaskRun

    # Each write skips at most two requests per kind, so this backlog takes several.
    monkeypatch.setattr(store, "_cleanup_batch_size", 2)
    task = _due_task(store)
    now = task.created_at + 10
    waiting = [
        store.request_manual_run(
            task, now=now + n, trigger_key=f"manual:{n}", host_id=task.host_id
        )
        for n in range(8)
    ]
    with store._session_immediate("test_request_from_before_trigger_kind") as session:
        session.execute(
            update(SqlScheduledTaskRun)
            .where(SqlScheduledTaskRun.id == waiting[-1].id)
            .values(trigger_kind=None)
        )

    reads = _bounded_run_reads(store, lambda: pause(store, task))

    # Each page of waiting requests, of either kind, is a seek that stops at its limit.
    request_reads = [plan for statement, plan in reads if "trigger_kind" in statement]
    assert request_reads
    for plan in request_reads:
        _assert_seeks(plan, "ix_scheduled_task_runs_task_status", "status=?", "trigger_kind")
    # Every request made before the pause is skipped by the time it commits, newest
    # included, and resuming doesn't bring any back.
    assert store.list_pending_runs() == []
    store.update(task.id, state="active")
    for request in waiting:
        assert store.claim_pending_run(request, now=now + 9, lease_seconds=120) is None
        dropped = store.get_run(request.id)
        assert (dropped.status, dropped.error_code) == ("skipped", "task_paused")
    # Run now still starts the paused task, even if it is paused again meanwhile.
    store.update(task.id, state="paused")
    later = store.request_manual_run(
        store.get(task.id), now=now + 10, trigger_key="manual:later", host_id=task.host_id
    )
    store.update(task.id, state="paused")
    claimed_task, claimed = store.claim_pending_run(later, now=now + 11, lease_seconds=120)
    assert (claimed_task.state, claimed.status) == ("paused", "starting")


_PAGE_WRITE = "cancel_run_now_requests_before_pause"


@pytest.mark.parametrize(
    ("waiting", "arrivals", "paused", "pausing_writes", "page_writes", "left_waiting"),
    [
        (2, "none", True, 1, 0, 0),
        (5, "none", True, 2, 3, 0),
        (3, "before_the_second_pausing_write", True, 3, 4, 0),
        (0, "before_every_pausing_write", False, 3, 4, 3),
        (3, "before_every_page_write", False, 1, 3, 6),
    ],
    ids=[
        "a_page_waiting",
        "over_a_page_waiting",
        "arriving_once",
        "arriving_before_every_pausing_write",
        "arriving_before_every_page_write",
    ],
)
def test_a_pause_cancels_run_now_requests_that_keep_arriving(
    store: SqlAlchemyScheduledTaskStore,
    monkeypatch,
    waiting: int,
    arrivals: str,
    paused: bool,
    pausing_writes: int,
    page_writes: int,
    left_waiting: int,
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    # Each write skips at most two requests per kind, and a pause makes at most three
    # page writes that leave some waiting.
    monkeypatch.setattr(store, "_cleanup_batch_size", 2)
    monkeypatch.setattr(sqlalchemy_store, "_PAUSE_PAGE_WRITES", 3)
    task = _due_task(store)
    requested = 0

    def request_runs(count: int) -> None:
        nonlocal requested
        for _ in range(count):
            requested += 1
            store.request_manual_run(
                task,
                now=task.created_at + requested,
                trigger_key=f"manual:{requested}",
                host_id=task.host_id,
            )

    request_runs(waiting)
    writes = {"update_task": 0, _PAGE_WRITE: 0}
    real_transaction = sqlalchemy_store.run_write_transaction

    def arrive_before(operation: str) -> bool:
        if operation == _PAGE_WRITE:
            return arrivals == "before_every_page_write"
        return arrivals == "before_every_pausing_write" or (
            arrivals == "before_the_second_pausing_write" and writes[operation] == 2
        )

    def transaction(session_maker, operation, write, **kwargs):
        if operation in writes:
            writes[operation] += 1
            if arrive_before(operation):
                # Over a page, committed by Run now between the pause's writes.
                request_runs(3)
        return real_transaction(session_maker, operation, write, **kwargs)

    monkeypatch.setattr(sqlalchemy_store, "run_write_transaction", transaction)

    if paused:
        assert store.update(task.id, state="paused").state == "paused"
    else:
        with pytest.raises(OmnigentError) as refused:
            store.update(task.id, state="paused")
        assert refused.value.code == ErrorCode.CONFLICT
        assert sqlalchemy_store._PAUSE_UNFINISHED in str(refused.value)
        assert store.get(task.id).state == "active"
    assert (writes["update_task"], writes[_PAGE_WRITE]) == (pausing_writes, page_writes)
    runs = store.list_runs(task.id)[0]
    assert len(runs) == requested
    # The requests an unfinished pause skipped stay skipped, so pausing again carries on.
    assert sum(run.status == "scheduled" for run in runs) == left_waiting
    assert all(
        (run.status, run.error_code) == ("skipped", "task_paused")
        for run in runs
        if run.status != "scheduled"
    )


@pytest.mark.parametrize("rejected_by", ["stale_schedule", "guard"])
@pytest.mark.parametrize("changed", ["before_the_pause", "after_its_first_try"])
def test_a_rejected_pause_leaves_run_now_requests_waiting(
    store: SqlAlchemyScheduledTaskStore, monkeypatch, rejected_by: str, changed: str
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    # Over a page waiting, so a pause past its first try skips them in page writes.
    monkeypatch.setattr(store, "_cleanup_batch_size", 2)
    task = _due_task(store)
    now = task.created_at + 10
    waiting = [
        store.request_manual_run(task, now=now, trigger_key=f"manual:{n}", host_id=task.host_id)
        for n in range(3)
    ]
    snapshot = store.get(task.id)
    refusing = False

    def change() -> None:
        nonlocal refusing
        if rejected_by == "stale_schedule":
            store.update(task.id, rrule="FREQ=DAILY")
        else:
            refusing = True

    def guard(_current: Any) -> None:
        if refusing:
            raise OmnigentError("The automation changed; retry", code=ErrorCode.CONFLICT)

    real_transaction = sqlalchemy_store.run_write_transaction
    page_writes = 0

    def transaction(session_maker, operation, write, **kwargs):
        nonlocal page_writes
        if operation == _PAGE_WRITE:
            page_writes += 1
            if page_writes == 1 and changed == "after_its_first_try":
                change()
        return real_transaction(session_maker, operation, write, **kwargs)

    monkeypatch.setattr(sqlalchemy_store, "run_write_transaction", transaction)
    if changed == "before_the_pause":
        change()
    pause = (
        {"expected_schedule": snapshot} if rejected_by == "stale_schedule" else {"guard": guard}
    )
    with pytest.raises(OmnigentError) as refused:
        store.update(task.id, state="paused", **pause)
    assert refused.value.code == ErrorCode.CONFLICT
    assert store.get(task.id).state == "active"
    # A page write runs the same checks as the pausing write, so nothing was cancelled.
    assert page_writes == (1 if changed == "after_its_first_try" else 0)
    assert sorted(run.id for run in store.list_pending_runs()) == sorted(
        request.id for request in waiting
    )


def test_run_now_requests_for_a_deleted_task_never_start(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _due_task(store)
    now = task.created_at + 10
    pending = store.request_manual_run(task, now=now, trigger_key="manual:a", host_id=None)
    # A deletion that has not purged history yet: the claim records the skip.
    store.update(task.id, state="deleted")
    # Pausing a deleted task finds nothing, and leaves its request alone.
    assert store.update(task.id, state="paused") is None
    assert [run.id for run in store.list_pending_runs()] == [pending.id]
    assert store.claim_pending_run(pending, now=now + 1, lease_seconds=120) is None
    assert store.list_pending_runs() == []
    assert store.get(task.id) is None
    assert store.request_manual_run(task, now=now, trigger_key="manual:b", host_id=None) is None


def test_run_now_request_follows_a_target_change_before_its_claim(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from omnigent.server.scheduled.schedule import sandbox_host_id

    task = _due_task(store)
    now = task.created_at + 10
    pending = store.request_manual_run(task, now=now, trigger_key="manual:a", host_id=task.host_id)
    store.update(task.id, execution_target="managed_sandbox", host_id=None, workspace=None)
    # The request moves to its new sandbox host and waits for that host's owner.
    assert store.claim_pending_run(pending, now=now + 1, lease_seconds=120) is None
    [moved] = store.list_pending_runs()
    assert moved.host_id == sandbox_host_id(task.id, task.workspace_id, "manual:a")
    claimed_task, claimed = store.claim_pending_run(moved, now=now + 2, lease_seconds=120)
    assert claimed_task.execution_target == "managed_sandbox"
    assert (claimed.status, claimed.host_id) == ("starting", moved.host_id)


@pytest.mark.parametrize("phase", ["request", "claim", "retry"])
def test_manual_requests_stay_bound_to_the_authorized_session(store, phase) -> None:
    from omnigent.errors import OmnigentError
    from omnigent.server.scheduled.schedule import manual_trigger_key, retry_trigger_key

    task = store.update(
        _due_task(store).id, session_mode="continue", session_id=_uid("authorized")
    )
    now = task.created_at + 10
    key = manual_trigger_key(task.session_id)
    if phase == "retry":
        key = retry_trigger_key(key)
    if phase == "request":
        store.update(task.id, session_id=_uid("changed"))
        with pytest.raises(OmnigentError, match="target changed"):
            store.request_manual_run(task, now=now, trigger_key=key, host_id=task.host_id)
        assert store.list_pending_runs() == []
        return
    pending = store.request_manual_run(task, now=now, trigger_key=key, host_id=task.host_id)
    store.update(task.id, session_id=_uid("changed"))
    assert store.claim_pending_run(pending, now=now + 1, lease_seconds=120) is None
    assert store.get_run(pending.id).status == "skipped"
    assert store.get_run(pending.id).error_code == "authorized_session_changed"


def _failed_claim(
    store: SqlAlchemyScheduledTaskStore,
    task,
    *,
    retryable: bool = True,
    after: int = 30,
    error_code: str = "host_offline",
    status: str = "failed",
):
    """Claim *task*'s due occurrence and fail (or skip) its startup *after* seconds later."""
    now = task.next_run_at
    run = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=after + 90
    )
    return store.transition_starting_run(
        run,
        now=lambda: now + after,
        status=status,
        error_code=error_code,
        retryable=retryable,
    )


def _fail_waiting_try(store: SqlAlchemyScheduledTaskStore, waiting, error_code: str):
    """Claim a waiting retry or deferred start when it is due and fail its startup."""
    _, claimed = store.claim_pending_run(waiting, now=waiting.scheduled_at, lease_seconds=120)
    assert claimed is not None, "the waiting try was cancelled when claimed"
    return store.transition_starting_run(
        claimed,
        now=lambda: waiting.scheduled_at + 5,
        status="failed",
        error_code=error_code,
        retryable=True,
    )


def _pending_retries(store: SqlAlchemyScheduledTaskStore, task_id: str):
    return [run for run in store.list_pending_runs() if run.scheduled_task_id == task_id]


def _bounded_run_reads(store: SqlAlchemyScheduledTaskStore, action) -> list[tuple[str, str]]:
    """The ``LIMIT`` reads of ``scheduled_task_runs`` that *action* makes, with their plans.

    A plan is SQLite's ``EXPLAIN QUERY PLAN`` output, or ``""`` on another engine.
    """
    from sqlalchemy import event

    queries = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM scheduled_task_runs" in statement and "LIMIT" in statement:
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        action()
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)
    if store._engine.dialect.name != "sqlite":
        return [(statement, "") for statement, _ in queries]
    with store._engine.connect() as connection:
        return [
            (
                statement,
                str(
                    connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
                ),
            )
            for statement, parameters in queries
        ]


def _assert_seeks(plan: str, index: str, *terms: str) -> None:
    """*plan* seeks *index* on every one of *terms*, e.g. ``"status=?"``, without sorting.

    A term in the seek is not filtered after it, so the read stops at its limit. An
    engine that reports no plan passes.
    """
    if plan:
        assert index in plan and "SEARCH" in plan and "TEMP B-TREE" not in plan, plan
        assert all(term in plan for term in terms), plan


@pytest.mark.parametrize(
    "sandbox_session_mode",
    [None, "new", "continue"],
    ids=["connected_host", "new_sandbox_each_run", "one_sandbox_for_a_continued_session"],
)
def test_a_failed_startup_is_retried_until_its_retries_run_out(
    store: SqlAlchemyScheduledTaskStore, sandbox_session_mode: str | None
) -> None:
    from omnigent.server.scheduled.schedule import continued_sandbox_host_id, sandbox_host_id

    task = store.update(_due_task(store).id, max_retries=2)
    if sandbox_session_mode is not None:
        task = store.update(
            task.id,
            execution_target="managed_sandbox",
            session_mode=sandbox_session_mode,
            host_id=None,
            workspace=None,
        )

    def host_of(trigger_key: str) -> str | None:
        """The host a retry is routed by: the scheduler replica that owns it starts it."""
        if sandbox_session_mode is None:
            return task.host_id
        if sandbox_session_mode == "continue":
            return continued_sandbox_host_id(task.id, task.workspace_id)
        # A new sandbox of its own, named by the retry's key.
        return sandbox_host_id(task.id, task.workspace_id, trigger_key)

    failed = _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)
    first_key = f"retry:1:schedule:{task.next_run_at}"
    assert (retry.status, retry.trigger_key, retry.host_id) == (
        "scheduled",
        first_key,
        host_of(first_key),
    )
    # Due as soon as it is recorded.
    assert retry.scheduled_at == failed.finished_at
    _, claimed = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=120)
    store.transition_starting_run(
        claimed,
        now=lambda: retry.scheduled_at + 5,
        status="failed",
        error_code="host_offline",
        retryable=True,
    )
    [second] = _pending_retries(store, task.id)
    assert second.trigger_key == f"retry:2:schedule:{task.next_run_at}"
    assert second.host_id == host_of(second.trigger_key)
    _, claimed = store.claim_pending_run(second, now=second.scheduled_at, lease_seconds=120)
    store.transition_starting_run(
        claimed,
        now=lambda: second.scheduled_at + 5,
        status="failed",
        error_code="host_offline",
        retryable=True,
    )
    assert _pending_retries(store, task.id) == []


@pytest.mark.parametrize(
    ("max_retries", "retryable", "after", "retried"),
    [
        (0, True, 30, False),
        (1, False, 30, False),
        # The next occurrence comes due an hour after the failed one.
        (1, True, 3599, True),
        (1, True, 3600, False),
    ],
    ids=[
        "retries_off",
        "prompt_may_have_been_sent",
        "next_run_is_a_second_away",
        "next_run_is_due",
    ],
)
def test_a_failed_startup_is_retried_unless_something_rules_it_out(
    store: SqlAlchemyScheduledTaskStore,
    max_retries: int,
    retryable: bool,
    after: int,
    retried: bool,
) -> None:
    task = store.update(_due_task(store).id, max_retries=max_retries)
    _failed_claim(store, task, retryable=retryable, after=after)
    assert len(_pending_retries(store, task.id)) == int(retried)


def test_a_rate_limited_startup_is_deferred_with_backoff_until_its_deadline(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled.schedule import deferred_start_delay_s
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    # At the top of its jitter each deferred start waits its full step.
    monkeypatch.setattr(
        sqlalchemy_store,
        "deferred_start_delay_s",
        lambda attempt: deferred_start_delay_s(attempt, jitter=lambda: 1.0),
    )
    task = _due_task(store)
    assert task.max_retries == 0
    due = task.next_run_at
    run = store.claim_scheduled_run(
        task, now=due, next_run_at=due + 3600, host_id=task.host_id, lease_seconds=120
    )
    failed_at = due + 30
    store.transition_starting_run(
        run, now=lambda: failed_at, status="failed", error_code="rate_limited", retryable=True
    )
    waits = []
    while pending := _pending_retries(store, task.id):
        [retry] = pending
        # Saved a second after it's due, like an ordinary retry.
        waits.append(retry.scheduled_at - 1 - failed_at)
        _, claimed = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=120)
        failed_at = retry.scheduled_at + 30
        store.transition_starting_run(
            claimed,
            now=lambda failed_at=failed_at: failed_at,
            status="failed",
            error_code="rate_limited",
            retryable=True,
        )
    # Outside max_retries, growing to the cap, and none due 30 minutes after the occurrence.
    assert waits == [30, 60, 120, 240, 300, 300, 300]


@pytest.mark.parametrize(
    ("edit", "kept"),
    [
        ({"state": "active"}, True),
        ({"max_retries": 0}, True),
        ({"max_retries": 1}, True),
        ({"state": "paused"}, False),
    ],
    ids=["unchanged_state", "unchanged_max_retries", "max_retries_below_the_attempt", "paused"],
)
def test_a_task_edit_keeps_a_waiting_deferred_start_unless_it_pauses_the_task(
    store: SqlAlchemyScheduledTaskStore, edit: dict, kept: bool
) -> None:
    task = _due_task(store)
    assert task.max_retries == 0
    _failed_claim(store, task, error_code="rate_limited")
    [deferred] = _pending_retries(store, task.id)
    _fail_waiting_try(store, deferred, "rate_limited")
    [waiting] = _pending_retries(store, task.id)
    assert waiting.trigger_key == f"retry:2:schedule:{task.next_run_at}"

    store.update(task.id, **edit)

    if kept:
        assert [run.id for run in _pending_retries(store, task.id)] == [waiting.id]
        _fail_waiting_try(store, waiting, "rate_limited")
    else:
        assert _pending_retries(store, task.id) == []
        assert store.list_runs(task.id)[0][0].error_code == "task_paused"


def test_a_deferred_start_claimed_before_it_is_due_starts_once(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    # A scheduler from before deferred starts claims every pending run on its next poll.
    task = _due_task(store)
    failed = _failed_claim(store, task, error_code="rate_limited")
    [deferred] = _pending_retries(store, task.id)
    assert deferred.scheduled_at > failed.finished_at

    first = store.claim_pending_run(deferred, now=failed.finished_at, lease_seconds=120)
    again = store.claim_pending_run(deferred, now=failed.finished_at, lease_seconds=120)

    assert first is not None and first[1].status == "starting"
    assert again is None


def test_deferred_starts_leave_the_tasks_retries_for_a_later_failure(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    occurrence = f"schedule:{task.next_run_at}"
    _failed_claim(store, task, error_code="rate_limited")
    [deferred] = _pending_retries(store, task.id)
    assert deferred.trigger_key == f"retry:1:{occurrence}"

    # Once the limit lifts the start fails for another reason: the task's one retry is left.
    failed = _fail_waiting_try(store, deferred, "launch_failed")
    [retry] = _pending_retries(store, task.id)
    assert (retry.trigger_key, retry.scheduled_at) == (f"retry:2:{occurrence}", failed.finished_at)
    _fail_waiting_try(store, retry, "launch_failed")
    assert _pending_retries(store, task.id) == []


def test_a_retry_is_dated_after_a_run_that_failed_in_the_second_it_was_due(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=2)
    failed = _failed_claim(store, task, after=0)
    [retry] = _pending_retries(store, task.id)
    # Runs dated the same second sort by ID, which could put the retry below its run.
    assert retry.scheduled_at == failed.scheduled_at + 1
    # It still starts at once, and so does a retry of it that fails as fast.
    _, claimed = store.claim_pending_run(retry, now=failed.scheduled_at, lease_seconds=120)
    store.transition_starting_run(
        claimed,
        now=lambda: failed.scheduled_at,
        status="failed",
        error_code="host_offline",
        retryable=True,
    )
    [second] = _pending_retries(store, task.id)
    assert second.scheduled_at == retry.scheduled_at + 1
    history = [run.id for run in store.list_runs(task.id)[0]]
    assert history == [second.id, retry.id, failed.id]


@pytest.mark.parametrize(
    "retry_claimed_first_after",
    [None, 0, 5],
    ids=["occurrence_claimed_first", "retry_claimed_first_when_due", "retry_claimed_first_later"],
)
def test_the_next_occurrence_supersedes_a_pending_retry(
    store: SqlAlchemyScheduledTaskStore, retry_claimed_first_after: int | None
) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)
    due = store.get(task.id)
    now = due.next_run_at + (retry_claimed_first_after or 0)
    if retry_claimed_first_after is not None:
        # A replica that doesn't own the due occurrence's host reaches the retry first.
        assert store.claim_pending_run(retry, now=now, lease_seconds=120) is None
    occurrence = store.claim_scheduled_run(
        due,
        now=now,
        next_run_at=due.next_run_at + 3600,
        host_id=due.host_id,
        lease_seconds=120,
    )
    assert occurrence is not None and occurrence.status == "starting"
    assert _pending_retries(store, task.id) == []
    superseded = store.get_run(retry.id)
    # The code is the whole reason; a detail would only repeat it in the run list.
    assert (superseded.status, superseded.error_code, superseded.error) == (
        "skipped",
        "retry_superseded",
        None,
    )


@pytest.mark.parametrize("retryable", [True, False])
def test_a_startup_skipped_for_an_offline_host_is_retried_and_stays_the_latest_run(
    store: SqlAlchemyScheduledTaskStore, retryable: bool
) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    _failed_claim(store, task, status="skipped", retryable=retryable)

    retries = _pending_retries(store, task.id)
    assert [retry.trigger_key for retry in retries] == (
        [f"retry:1:schedule:{task.next_run_at}"] if retryable else []
    )
    # Turning retries off drops the waiting one; the skip it followed is the latest run.
    store.update(task.id, max_retries=0)
    assert store.list_latest_runs_for_tasks([task.id]) == {
        task.id: LatestRunSummary(status="skipped", error_code="host_offline")
    }
    assert store.list_inbox_failures(owner_user_id=None)[0] == []


def test_an_offline_skipped_retry_stays_the_latest_run_once_a_later_retry_is_paused(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A retry skipped for an offline host stays the latest run once a later retry is paused."""
    task = store.update(_due_task(store).id, max_retries=2)
    _failed_claim(store, task, error_code="launch_failed")
    [offline_retry] = _pending_retries(store, task.id)
    _, claimed = store.claim_pending_run(
        offline_retry, now=offline_retry.scheduled_at, lease_seconds=120
    )
    store.transition_starting_run(
        claimed,
        now=lambda: offline_retry.scheduled_at + 5,
        status="skipped",
        error_code="host_offline",
        retryable=True,
    )
    [paused_retry] = _pending_retries(store, task.id)

    store.update(task.id, state="paused")

    assert store.get_run(paused_retry.id).error_code == "task_paused"
    assert store.list_latest_runs_for_tasks([task.id]) == {
        task.id: LatestRunSummary(status="skipped", error_code="host_offline")
    }
    assert store.list_inbox_failures(owner_user_id=None)[0] == []


@pytest.mark.parametrize(
    ("newer_skipped_retries", "expected"),
    [
        # Still among the newest 20 skipped retries, so the offline skip is the latest run.
        (
            19,
            LatestRunSummary(status="skipped", error_code="host_offline"),
        ),
        # Past the 20-retry lookback, so the latest run is the failure the skip retried.
        (
            20,
            LatestRunSummary(status="failed", error_code="launch_failed"),
        ),
    ],
)
def test_an_offline_skip_is_found_only_within_the_retry_lookback(
    store: SqlAlchemyScheduledTaskStore,
    newer_skipped_retries: int,
    expected: LatestRunSummary,
) -> None:
    """The latest-run reads search only the task's newest skipped retries for an offline skip."""
    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.db.enum_codecs import (
        encode_scheduled_task_run_status,
        encode_scheduled_task_run_trigger_kind,
    )

    task = store.update(_due_task(store).id, max_retries=1)
    _failed_claim(store, task, error_code="launch_failed")
    [offline_retry] = _pending_retries(store, task.id)
    _, claimed = store.claim_pending_run(
        offline_retry, now=offline_retry.scheduled_at, lease_seconds=120
    )
    store.transition_starting_run(
        claimed,
        now=lambda: offline_retry.scheduled_at + 5,
        status="skipped",
        error_code="host_offline",
        retryable=True,
    )
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlScheduledTaskRun),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "id": _uid(f"newer_paused_retry_{index}"),
                    "scheduled_task_id": task.id,
                    "status": encode_scheduled_task_run_status("skipped"),
                    "trigger_kind": encode_scheduled_task_run_trigger_kind("retry"),
                    "error_code": "task_paused",
                    "scheduled_at": offline_retry.scheduled_at + 10 + index,
                }
                for index in range(newer_skipped_retries)
            ],
        )

    assert store.list_latest_runs_for_tasks([task.id]) == {task.id: expected}


def _offline_retried_task(store: SqlAlchemyScheduledTaskStore, seed: str):
    """A task whose run and its one retry were both skipped while its host was offline."""
    task = store.update(_due_task(store, seed).id, max_retries=1)
    _failed_claim(store, task, status="skipped")
    [retry] = _pending_retries(store, task.id)
    _, claimed = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=120)
    store.transition_starting_run(
        claimed,
        now=lambda: retry.scheduled_at + 5,
        status="skipped",
        error_code="host_offline",
        retryable=True,
    )
    assert _pending_retries(store, task.id) == []
    return task


def test_latest_run_reads_stay_flat_while_hosts_stay_offline(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """A retry skipped for an offline host is the latest run, so it needs no extra reads."""

    def run_reads(tasks) -> int:
        with recorded_statements(engines=[store._engine]) as statements:
            latest = store.list_latest_runs_for_tasks([task.id for task in tasks])
            failures = store.list_inbox_failures(owner_user_id=None)[0]
        assert latest == {
            task.id: LatestRunSummary(status="skipped", error_code="host_offline")
            for task in tasks
        }
        assert failures == []
        return len([sql for sql in statements if "scheduled_task_runs" in sql])

    tasks = [_offline_retried_task(store, "offline_0")]
    assert run_reads(tasks) == 2
    tasks += [_offline_retried_task(store, f"offline_{index}") for index in range(1, 5)]
    # One latest-run read and one Inbox read, however many tasks are offline.
    assert run_reads(tasks) == 2


@pytest.mark.parametrize(
    ("edit", "error_code"),
    [
        (lambda store, task: store.update(task.id, state="paused"), "task_paused"),
        (lambda store, task: store.pause_invalid_schedule(store.get(task.id)), "task_paused"),
        (lambda store, task: store.update(task.id, max_retries=0), "retry_cancelled"),
    ],
    ids=["paused", "paused_for_an_invalid_schedule", "retries_off"],
)
def test_a_waiting_retry_is_dropped_as_soon_as_its_task_no_longer_retries(
    store: SqlAlchemyScheduledTaskStore, edit: Callable[..., Any], error_code: str
) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)

    edit(store, task)

    # Dropped by the edit itself: a scheduler from before retries starts every pending
    # run unchecked, so none may be left for it.
    assert _pending_retries(store, task.id) == []
    skipped = store.get_run(retry.id)
    assert (skipped.status, skipped.error_code, skipped.error) == ("skipped", error_code, None)
    # Undoing the edit doesn't bring it back.
    store.update(task.id, state="active", max_retries=1)
    assert store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=120) is None
    assert _pending_retries(store, task.id) == []


def test_a_lower_retry_limit_keeps_a_waiting_retry_it_still_allows(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=2)
    _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)

    store.update(task.id, max_retries=1, name="renamed")

    assert [run.id for run in _pending_retries(store, task.id)] == [retry.id]


def test_the_last_occurrence_is_retried_after_it_completes_its_task(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    now = task.next_run_at
    last = store.claim_scheduled_run(
        task, now=now, next_run_at=None, host_id=task.host_id, lease_seconds=120
    )
    assert store.get(task.id).state == "completed"
    store.transition_starting_run(
        last, now=lambda: now + 30, status="failed", error_code="host_offline", retryable=True
    )
    [retry] = _pending_retries(store, task.id)
    _, claimed = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=120)
    assert (claimed.status, claimed.trigger_key) == ("starting", f"retry:1:schedule:{now}")


def test_a_late_failure_is_not_retried_once_the_next_occurrence_started(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    first_at = task.next_run_at
    first = store.claim_scheduled_run(
        task, now=first_at, next_run_at=first_at + 3600, host_id=task.host_id, lease_seconds=7200
    )
    due = store.get(task.id)
    store.claim_scheduled_run(
        due,
        now=first_at + 3600,
        next_run_at=first_at + 7200,
        host_id=due.host_id,
        lease_seconds=120,
    )
    # The first startup outlived the schedule's interval; its retry would still be
    # due before the occurrence after the one that already started.
    store.transition_starting_run(
        first,
        now=lambda: first_at + 3601,
        status="failed",
        error_code="sandbox_registration_timeout",
        retryable=True,
    )
    assert _pending_retries(store, task.id) == []


def test_a_late_retry_failure_is_judged_by_its_occurrence_not_its_own_date(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    task = store.update(_due_task(store).id, max_retries=2)
    first_at = task.next_run_at
    _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)
    _, retrying = store.claim_pending_run(retry, now=retry.scheduled_at, lease_seconds=7200)
    # A schedule edit brought the next occurrence forward, to before the retry's date.
    earlier = retry.scheduled_at - 10
    with store._session_immediate("test_schedule_edit") as session:
        session.execute(update(SqlScheduledTask).values(next_run_at=earlier))
    due = store.get(task.id)
    assert first_at < due.next_run_at < retry.scheduled_at
    store.claim_scheduled_run(
        due,
        now=retry.scheduled_at + 1,
        next_run_at=first_at + 7200,
        host_id=due.host_id,
        lease_seconds=120,
    )
    store.transition_starting_run(
        retrying,
        now=lambda: retry.scheduled_at + 2,
        status="failed",
        error_code="host_offline",
        retryable=True,
    )
    # That occurrence is later than the one the retry tried, and already runs the prompt.
    assert _pending_retries(store, task.id) == []


def test_a_task_has_one_waiting_retry_at_a_time(store: SqlAlchemyScheduledTaskStore) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    failed = _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)
    now = failed.finished_at + 1
    manual = store.request_manual_run(
        store.get(task.id), now=now, trigger_key="manual:abc", host_id=task.host_id
    )
    _, claimed = store.claim_pending_run(manual, now=now, lease_seconds=120)
    store.transition_starting_run(
        claimed, now=lambda: now + 5, status="failed", error_code="host_offline", retryable=True
    )
    # The retry already waiting runs the prompt, so the Run now failure adds none.
    assert [run.id for run in _pending_retries(store, task.id)] == [retry.id]


def test_a_retry_that_never_started_leaves_its_failure_as_the_latest_run(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=1)
    at = task.next_run_at - 3500
    failures: list[str] = []

    def fail_a_run_now() -> str:
        """Fail a Run now in the second it was asked for; return the newest failure's ID."""
        manual = store.request_manual_run(
            store.get(task.id),
            now=at,
            trigger_key=f"manual:{len(failures)}",
            host_id=task.host_id,
        )
        _, claimed = store.claim_pending_run(manual, now=at, lease_seconds=120)
        failed = store.transition_starting_run(
            claimed, now=lambda: at, status="failed", error_code="host_offline", retryable=True
        )
        failures.append(failed.id)
        # Runs dated the same second sort by ID.
        return max(failures)

    def latest() -> tuple[str, list[str]]:
        failures = store.list_inbox_failures(owner_user_id=None)[0]
        status = store.list_latest_run_status_for_tasks([task.id])[task.id]
        return status, [failure.run_id for failure in failures]

    # A cancelled retry is dated a second after the failure it followed, so when
    # failures share a second any number of them pile up above the newest failure.
    for _ in range(6):
        newest_failure = fail_a_run_now()
        # A waiting retry is the latest run: the failure is not final yet.
        assert latest() == ("scheduled", [])
        store.update(task.id, max_retries=0)
        assert latest() == ("failed", [newest_failure])
        store.update(task.id, max_retries=1)

    newest_failure = fail_a_run_now()
    store.update(task.id, state="paused")
    assert latest() == ("failed", [newest_failure])
    assert {run.status for run in store.list_runs(task.id, limit=7)[0]} == {"skipped"}


def test_retry_bookkeeping_seeks_the_runs_it_needs_and_no_others(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import _LATEST_RUN_CLASSES

    task = store.update(_due_task(store).id, max_retries=1)

    def fail_then_read_the_latest_run() -> None:
        _failed_claim(store, task)
        store.list_latest_run_status_for_tasks([task.id])
        store.list_inbox_failures(owner_user_id=None)

    reads = _bounded_run_reads(store, fail_then_read_the_latest_run)
    # A waiting retry, a later occurrence, and a task's newest runs.
    kinds = set()
    for statement, plan in reads:
        if "ORDER BY" in statement:
            kinds.add("newest")
            _assert_seeks(plan, "ix_scheduled_task_runs_scheduled_task_id", "scheduled_task_id=?")
        elif "scheduled_at >" in statement:
            kinds.add("later")
            _assert_seeks(
                plan,
                "ix_scheduled_task_runs_task_status",
                "status=?",
                "trigger_kind=?",
                "scheduled_at>?",
            )
        else:
            kinds.add("waiting")
            _assert_seeks(plan, "ix_scheduled_task_runs_task_status", "status=?", "trigger_kind=?")
    assert kinds == {"newest", "later", "waiting"}

    # Behind a retry that never started, the latest-run lookups seek the newest run of
    # every other status and kind, and of an offline-skipped retry, not the history.
    store.update(task.id, max_retries=0)
    reads = _bounded_run_reads(store, lambda: store.list_inbox_failures(owner_user_id=None))
    [(statement, plan)] = [read for read in reads if "UNION ALL" in read[0]]
    # The offline-skipped retries add one LIMIT, their lookback.
    assert statement.count("LIMIT") == len(_LATEST_RUN_CLASSES) + 1 == 24
    if plan:
        seek = (
            "SEARCH scheduled_task_runs USING INDEX ix_scheduled_task_runs_task_status "
            "(workspace_id=? AND scheduled_task_id=? AND status=? AND trigger_kind=?)"
        )
        assert plan.count(seek) == len(_LATEST_RUN_CLASSES) + 1, plan
        assert "SCAN scheduled_task_runs" not in plan and "TEMP B-TREE" not in plan, plan


def test_an_overlapping_occurrence_is_recorded_as_skipped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="skip")
    now = task.next_run_at
    # The run that kept the task busy has ended: nothing is skipped, and nothing advances.
    assert (
        store.skip_overlapping_occurrence(
            task, now=now, next_run_at=now + 3600, host_id=task.host_id, running_since=0
        )
        is None
    )
    assert (store.get(task.id).next_run_at, store.list_runs(task.id)[0]) == (now, [])
    # A busy session, which no run row shows, is not checked again.
    skipped = store.skip_overlapping_occurrence(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, running_since=None
    )
    assert (skipped.status, skipped.error_code, skipped.error, skipped.trigger_key) == (
        "skipped",
        "previous_run_active",
        None,
        f"schedule:{now}",
    )
    assert (skipped.scheduled_at, skipped.finished_at, skipped.fired_at) == (now, now, None)
    after = store.get(task.id)
    assert (after.next_run_at, after.state) == (now + 3600, "active")
    # The occurrence was decided; a stale snapshot can neither skip nor claim it again.
    assert (
        store.skip_overlapping_occurrence(
            task, now=now, next_run_at=now + 3600, host_id=None, running_since=None
        )
        is None
    )
    assert (
        store.claim_scheduled_run(
            task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
        )
        is None
    )


def test_an_occurrence_can_be_skipped_for_another_reason(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="allow")
    now = task.next_run_at
    skipped = store.skip_overlapping_occurrence(
        task,
        now=now,
        next_run_at=now + 3600,
        host_id=task.host_id,
        running_since=None,
        error_code="session_awaiting_answer",
    )
    assert (skipped.status, skipped.error_code) == ("skipped", "session_awaiting_answer")
    assert store.get(task.id).next_run_at == now + 3600


def test_a_skipped_occurrence_supersedes_a_waiting_retry(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=1, overlap_mode="skip")
    _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)
    due = store.get(task.id)
    store.skip_overlapping_occurrence(
        due,
        now=due.next_run_at,
        next_run_at=due.next_run_at + 3600,
        host_id=due.host_id,
        running_since=None,
    )
    # The next occurrence came due, so the retry is dropped as it is by a claim.
    superseded = store.get_run(retry.id)
    assert (superseded.status, superseded.error_code) == ("skipped", "retry_superseded")


@pytest.mark.parametrize("mode", ["skip", "allow"])
def test_a_due_occurrence_is_not_claimed_beside_a_run_that_began_after_the_overlap_check(
    store: SqlAlchemyScheduledTaskStore, mode: str
) -> None:
    task = store.update(_due_task(store).id, max_retries=1, overlap_mode=mode)
    _failed_claim(store, task)
    [retry] = _pending_retries(store, task.id)
    due = store.get(task.id)
    now = due.next_run_at
    # The scheduler's check finds nothing going: a retry that waits is not a run.
    assert not store.has_unfinished_run(task.id, running_since=0)
    # Another replica, which read the clock before the occurrence came due, starts the retry.
    assert store.claim_pending_run(retry, now=now - 1, lease_seconds=120) is not None

    claimed = store.claim_scheduled_run(
        due,
        now=now,
        next_run_at=now + 3600,
        host_id=due.host_id,
        lease_seconds=120,
        # The scheduler asks for the second check only where it made the first.
        **({"running_since": 0} if mode == "skip" else {}),
    )

    if mode == "allow":
        # An automation that allows overlap starts beside the retry, unchecked.
        assert claimed.status == "starting"
        return
    assert claimed is None
    # Nothing was decided: the occurrence is still due, and the next poll skips it.
    assert store.get(task.id).next_run_at == now
    skipped = store.skip_overlapping_occurrence(
        due, now=now, next_run_at=now + 3600, host_id=due.host_id, running_since=0
    )
    assert (skipped.status, skipped.error_code) == ("skipped", "previous_run_active")


def test_a_late_failure_is_retried_when_the_next_occurrence_was_only_skipped(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=1, overlap_mode="skip")
    first_at = task.next_run_at
    first = store.claim_scheduled_run(
        task, now=first_at, next_run_at=first_at + 3600, host_id=task.host_id, lease_seconds=7200
    )
    due = store.get(task.id)
    # The first run is still starting, so the check under the lock agrees.
    store.skip_overlapping_occurrence(
        due, now=first_at + 3600, next_run_at=first_at + 7200, host_id=due.host_id, running_since=0
    )
    store.transition_starting_run(
        first,
        now=lambda: first_at + 3601,
        status="failed",
        error_code="sandbox_registration_timeout",
        retryable=True,
    )
    # The skipped occurrence ran nothing, so the retry is this period's only run.
    [retry] = _pending_retries(store, task.id)
    assert retry.trigger_key == f"retry:1:schedule:{first_at}"


def test_one_overlapping_occurrence_is_queued_and_later_ones_skip(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="queue")
    first_due = task.next_run_at
    queued = store.queue_overlapping_occurrence(
        task, now=first_due, next_run_at=first_due + 3600, host_id=task.host_id
    )
    assert (queued.status, queued.trigger_key, queued.finished_at) == (
        "scheduled",
        f"schedule:{first_due}",
        None,
    )
    assert store.has_queued_run(task)
    assert store.get_run_task(queued) == store.get(task.id)
    # Queued runs aren't the previous run; they wait for it.
    assert not store.has_unfinished_run(task.id, running_since=0)

    later = store.get(task.id)
    full = store.queue_overlapping_occurrence(
        later, now=later.next_run_at, next_run_at=later.next_run_at + 3600, host_id=task.host_id
    )
    assert (full.status, full.error_code, full.error) == ("skipped", "queue_full", None)

    # A queued occurrence starts like a pending request once the scheduler lets it.
    [pending] = [run for run in store.list_pending_runs() if run.scheduled_task_id == task.id]
    assert pending.id == queued.id
    now = later.next_run_at + 10
    # Decided on a task that has changed since, it stays queued for the next poll.
    assert store.claim_pending_run(pending, now=now, lease_seconds=120, queued_task=later) is None
    assert store.claim_pending_run(pending, now=now, lease_seconds=120) is None
    assert store.has_queued_run(task)
    _, claimed = store.claim_pending_run(
        pending, now=now, lease_seconds=120, queued_task=store.get(task.id)
    )
    assert (claimed.status, claimed.fired_at) == ("starting", now)
    assert not store.has_queued_run(task)


def _move_to_skip_through_allow(store: SqlAlchemyScheduledTaskStore, task: Any) -> None:
    store.update(task.id, overlap_mode="allow")
    # ``allow`` keeps the occurrence waiting, to start at the next poll.
    assert len(store.list_pending_runs()) == 1
    store.update(task.id, overlap_mode="skip")


@pytest.mark.parametrize(
    ("edit", "undo", "error_code"),
    [
        (
            lambda store, task: store.update(task.id, state="paused"),
            {"state": "active"},
            "task_paused",
        ),
        (
            lambda store, task: store.pause_invalid_schedule(store.get(task.id)),
            {"state": "active"},
            "task_paused",
        ),
        (
            lambda store, task: store.update(task.id, overlap_mode="skip"),
            {"overlap_mode": "queue"},
            "previous_run_active",
        ),
        (_move_to_skip_through_allow, {"overlap_mode": "queue"}, "previous_run_active"),
    ],
    ids=["paused", "paused_for_an_invalid_schedule", "moved_to_skip", "moved_to_skip_after_allow"],
)
def test_an_edit_that_rules_out_a_queued_occurrence_drops_it_at_once(
    store: SqlAlchemyScheduledTaskStore,
    edit: Callable[..., Any],
    undo: dict[str, str],
    error_code: str,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="queue")
    queued = store.queue_overlapping_occurrence(
        task, now=task.next_run_at, next_run_at=task.next_run_at + 3600, host_id=task.host_id
    )
    before = store.get(task.id)

    edit(store, task)

    # With the edit, not at the next poll: a scheduler from before queuing would
    # start a pending run at once, whatever its task's state or mode.
    assert store.list_pending_runs() == []
    dropped = store.get_run(queued.id)
    assert (dropped.status, dropped.error_code) == ("skipped", error_code)
    # Undoing the edit doesn't bring it back, whichever task snapshot a scheduler decided on.
    undone = store.update(task.id, **undo)
    now = task.next_run_at + 1
    for snapshot in (before, undone):
        claim = store.claim_pending_run(queued, now=now, lease_seconds=120, queued_task=snapshot)
        assert claim is None


def test_a_task_moved_to_allow_keeps_its_queued_occurrence_to_start(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="queue")
    queued = store.queue_overlapping_occurrence(
        task, now=task.next_run_at, next_run_at=task.next_run_at + 3600, host_id=task.host_id
    )

    allowed = store.update(task.id, overlap_mode="allow")

    assert [run.id for run in store.list_pending_runs()] == [queued.id]
    _, started = store.claim_pending_run(
        queued, now=task.next_run_at + 1, lease_seconds=120, queued_task=allowed
    )
    assert started.status == "starting"


def test_a_queued_occurrence_of_a_deleted_task_never_starts(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="queue")
    queued = store.queue_overlapping_occurrence(
        task, now=task.next_run_at, next_run_at=task.next_run_at + 3600, host_id=task.host_id
    )
    # A deletion that has not purged history yet: the claim records the skip.
    store.update(task.id, state="deleted")
    assert store.get_run_task(queued) is None
    assert store.claim_pending_run(queued, now=task.next_run_at + 1, lease_seconds=120) is None
    assert store.list_pending_runs() == []
    assert store.get(task.id) is None


def test_a_queued_occurrence_supersedes_a_waiting_retry_when_it_starts(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, max_retries=1, overlap_mode="queue")
    queued = store.queue_overlapping_occurrence(
        task, now=task.next_run_at, next_run_at=task.next_run_at + 3600, host_id=task.host_id
    )
    # A Run now request fails after the occurrence was queued, so its retry waits too.
    now = task.next_run_at + 10
    manual = store.request_manual_run(
        store.get(task.id), now=now, trigger_key="manual:abc", host_id=task.host_id
    )
    _, claimed = store.claim_pending_run(manual, now=now, lease_seconds=120)
    store.transition_starting_run(
        claimed, now=lambda: now + 5, status="failed", error_code="host_offline", retryable=True
    )
    [retry] = [run for run in store.list_pending_runs() if run.trigger_key.startswith("retry:")]
    current = store.get(task.id)

    _, started = store.claim_pending_run(
        queued, now=now + 20, lease_seconds=120, queued_task=current
    )

    assert started.status == "starting"
    # The retry would otherwise start beside the queued occurrence.
    superseded = store.get_run(retry.id)
    assert (superseded.status, superseded.error_code) == ("skipped", "retry_superseded")


def test_a_queued_occurrence_waits_for_a_run_that_started_after_the_scheduler_looked(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="queue")
    queued = store.queue_overlapping_occurrence(
        task, now=task.next_run_at, next_run_at=task.next_run_at + 3600, host_id=task.host_id
    )
    now = task.next_run_at + 10
    current = store.get(task.id)
    # Another replica takes a Run now request between the scheduler's check and its claim.
    manual = store.request_manual_run(
        current, now=now, trigger_key="manual:abc", host_id=task.host_id
    )
    _, started = store.claim_pending_run(manual, now=now, lease_seconds=120)
    assert store.claim_pending_run(queued, now=now, lease_seconds=120, queued_task=current) is None
    assert store.get_run(queued.id).status == "scheduled"

    store.transition_starting_run(
        started, now=lambda: now + 5, status="failed", error_code="host_offline"
    )
    _, claimed = store.claim_pending_run(
        queued, now=now + 6, lease_seconds=120, queued_task=current
    )
    assert claimed.status == "starting"


def test_a_queued_occurrence_waits_while_only_stale_runs_are_in_the_way(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import _RUNNING_RUN_READ_LIMIT

    task = store.update(_due_task(store).id, overlap_mode="queue")
    queued = store.queue_overlapping_occurrence(
        task, now=task.next_run_at, next_run_at=task.next_run_at + 3600, host_id=task.host_id
    )
    for index in range(_RUNNING_RUN_READ_LIMIT):
        store.create_run(_uid(f"stale-{index}"), task.id, "running", 500 + index)
    now = task.next_run_at + 10
    current = store.get(task.id)

    # A full page of stale runs could hide a newer one, so the start fails them and waits.
    assert store.claim_pending_run(queued, now=now, lease_seconds=120, queued_task=current) is None
    assert store.get_run(queued.id).status == "scheduled"
    _, claimed = store.claim_pending_run(
        queued, now=now + 1, lease_seconds=120, queued_task=current
    )

    assert claimed.status == "starting"


def test_the_queued_run_lookup_reads_a_tasks_pending_runs_not_its_history(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = store.update(_due_task(store).id, overlap_mode="queue")

    def look_then_queue() -> None:
        assert not store.has_queued_run(task)
        # Under the task lock, the write looks again before it queues the occurrence.
        store.queue_overlapping_occurrence(
            task, now=task.next_run_at, next_run_at=task.next_run_at + 3600, host_id=None
        )

    reads = _bounded_run_reads(store, look_then_queue)
    assert reads
    for _, plan in reads:
        _assert_seeks(plan, "ix_scheduled_task_runs_task_status", "status=?", "trigger_kind=?")


def test_unfinished_runs_are_those_starting_running_or_requested(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTaskRun

    task = store.update(_due_task(store).id, max_retries=1)
    assert not store.has_unfinished_run(task.id, running_since=0)
    _failed_claim(store, task)
    # A retry that hasn't started isn't going: the next occurrence supersedes it.
    assert len(_pending_retries(store, task.id)) == 1
    assert not store.has_unfinished_run(task.id, running_since=0)

    due = store.get(task.id)
    now = due.next_run_at
    run = store.claim_scheduled_run(
        due, now=now, next_run_at=now + 3600, host_id=due.host_id, lease_seconds=120
    )
    assert store.has_unfinished_run(task.id, running_since=0)
    store.transition_starting_run(
        run, now=lambda: now + 1, status="running", conversation_id=_uid("session")
    )
    assert store.has_unfinished_run(task.id, running_since=now - 1)
    # From the stale-run backstop's age on, nothing reports the run's end.
    assert not store.has_unfinished_run(task.id, running_since=now)
    store.request_manual_run(due, now=now + 2, trigger_key="manual:a", host_id=due.host_id)
    assert store.has_unfinished_run(task.id, running_since=now)

    # A request saved before runs recorded what started them can still be waiting
    # after the upgrade.
    requested = _due_task(store, "requested-before-the-upgrade")
    request = store.request_manual_run(
        requested, now=now, trigger_key="manual:old", host_id=requested.host_id
    )
    with store._session_immediate("test_request_from_before_trigger_kind") as session:
        session.execute(
            update(SqlScheduledTaskRun)
            .where(SqlScheduledTaskRun.id == request.id)
            .values(trigger_kind=None)
        )
    assert store.get_run(request.id).status == "scheduled"
    assert store.has_unfinished_run(requested.id, running_since=now)

    # A running run with no fire time ages from when it was scheduled.
    unfired = _due_task(store, "unfired")
    store.create_run(_uid("unfired-run"), unfired.id, "running", 500)
    assert store.has_unfinished_run(unfired.id, running_since=499)
    assert not store.has_unfinished_run(unfired.id, running_since=500)


@pytest.mark.parametrize("recent", [False, True], ids=["only_stale", "a_recent_run_too"])
def test_the_unfinished_run_lookup_fails_stale_runs_it_cannot_read_past(
    store: SqlAlchemyScheduledTaskStore, recent: bool
) -> None:
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import _RUNNING_RUN_READ_LIMIT

    task = _due_task(store)
    for index in range(_RUNNING_RUN_READ_LIMIT - 1):
        store.create_run(_uid(f"stale-{index}"), task.id, "running", 500 + index)
    # Less than a page of stale runs is read through.
    assert not store.has_unfinished_run(task.id, running_since=10_000)
    for index in range(_RUNNING_RUN_READ_LIMIT + 2):
        store.create_run(_uid(f"more-{index}"), task.id, "running", 600 + index)
    if recent:
        store.create_run(_uid("recent"), task.id, "running", 20_000)

    # A full page could hide a newer run. Each check fails a page, as the stale-run
    # backstop would, and reports a run unfinished until it can tell.
    answers = [store.has_unfinished_run(task.id, running_since=10_000) for _ in range(4)]

    assert (answers[0], answers[-1]) == (True, recent)
    runs = store.list_runs(task.id, limit=100)[0]
    failed = [run for run in runs if run.status == "failed"]
    assert {run.error_code for run in failed} <= {"incomplete"}
    assert [run.status for run in runs if run.scheduled_at == 20_000] == ["running"] * recent
    if not recent:
        # Every full page; the runs left are few enough to read through. With a recent
        # run, which page an engine reads first decides how many it has to fail.
        assert len(failed) == 2 * _RUNNING_RUN_READ_LIMIT


def test_an_occurrence_is_not_skipped_while_only_stale_runs_are_in_the_way(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import _RUNNING_RUN_READ_LIMIT

    task = store.update(_due_task(store).id, overlap_mode="skip")
    for index in range(_RUNNING_RUN_READ_LIMIT):
        store.create_run(_uid(f"stale-{index}"), task.id, "running", 500 + index)
    now = task.next_run_at

    skipped = store.skip_overlapping_occurrence(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, running_since=10_000
    )

    # The page is failed instead, and the occurrence stays due for the next poll.
    assert skipped is None
    assert store.get(task.id).next_run_at == now
    assert not store.has_unfinished_run(task.id, running_since=10_000)


def test_the_unfinished_run_lookup_seeks_one_status_at_a_time(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _due_task(store)
    reads = _bounded_run_reads(store, lambda: store.has_unfinished_run(task.id, running_since=0))
    # Starting runs, Run now requests with and without a trigger kind, and running runs;
    # never the finished history.
    assert ["trigger_kind" in statement for statement, _ in reads] == [False, True, True, False]
    for statement, plan in reads:
        terms = ("status=?", "trigger_kind=?") if "trigger_kind" in statement else ("status=?",)
        _assert_seeks(plan, "ix_scheduled_task_runs_task_status", *terms)


def test_switching_to_legacy_timers_skips_pending_run_now_requests(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _due_task(store)
    pending = store.request_manual_run(
        task, now=task.created_at + 10, trigger_key="manual:a", host_id=task.host_id
    )
    store.reset_dispatch_cursors()
    assert store.list_pending_runs() == []
    [run] = store.list_runs(task.id)[0]
    assert (run.id, run.status, run.error_code) == (pending.id, "skipped", "dispatch_disabled")
    assert store.claim_pending_run(pending, now=task.created_at + 11, lease_seconds=120) is None


def test_schedule_edits_and_run_now_metadata(store: SqlAlchemyScheduledTaskStore) -> None:
    task = _due_task(store)
    assert task.next_run_at > task.created_at
    metadata_update = store.update(task.id, last_run_at=task.created_at + 1)
    assert metadata_update.next_run_at == task.next_run_at
    assert store.update(task.id, state="paused").next_run_at is None
    assert store.update(task.id, state="active").next_run_at is not None
    assert store.update(task.id, state="deleted").next_run_at is None


@pytest.mark.parametrize("dispatch_enabled", [False, True])
def test_metadata_update_does_not_calculate_null_cursor(store, monkeypatch, dispatch_enabled):
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    task = _due_task(store)
    # A paused task has no next occurrence; neither metadata nor prompt edits
    # should invoke recurrence search, even if the rule would exhaust its budget.
    store.update(task.id, state="paused")
    store.configure_dispatch(dispatch_enabled)

    def unexpected_calculation(*args):
        pytest.fail("Metadata-only writes must not calculate a schedule")

    monkeypatch.setattr(sqlalchemy_store, "next_scheduled_time", unexpected_calculation)
    updated = store.update(task.id, last_run_at=task.created_at + 1, prompt="edited")
    assert updated.next_run_at is None
    assert updated.last_run_at == task.created_at + 1
    assert updated.prompt == "edited"


def test_duplicate_occurrence_advances_cursor_without_another_run(store):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    task = _due_task(store)
    now = task.next_run_at
    run = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
    )
    # A clock correction followed by a schedule edit can revisit an occurrence.
    with store._session_immediate("test_revisited_occurrence") as session:
        session.execute(
            update(SqlScheduledTask).where(SqlScheduledTask.id == task.id).values(next_run_at=now)
        )
    assert (
        store.claim_scheduled_run(
            store.get(task.id),
            now=now,
            next_run_at=now + 3600,
            host_id=task.host_id,
            lease_seconds=120,
        )
        is None
    )
    assert store.list_due_tasks(now) == []
    assert store.get(task.id).next_run_at == now + 3600
    assert store.list_runs(task.id)[0] == [run]


def test_invalid_schedule_pause_does_not_overwrite_edits_or_other_workspace(store):
    task = _due_task(store)
    with workspace_scope(42):
        assert not store.pause_invalid_schedule(task)
    store.update(task.id, rrule="FREQ=DAILY")
    assert not store.pause_invalid_schedule(task)
    assert store.get(task.id).state == "active"
    assert store.get(task.id).rrule == "FREQ=DAILY"


def test_legacy_schedule_initialization_does_not_overwrite_edit(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    task = _due_task(store)
    with store._session_immediate("test_legacy_task") as session:
        session.execute(
            update(SqlScheduledTask).where(SqlScheduledTask.id == task.id).values(next_run_at=None)
        )
    legacy = store.get(task.id)
    store.update(task.id, prompt="edited")
    assert not store.initialize_next_run_at(legacy, task.next_run_at)
    assert store.get(task.id).next_run_at is None
    assert store.initialize_next_run_at(store.get(task.id), task.next_run_at)
    assert not store.initialize_next_run_at(store.get(task.id), task.next_run_at)


@pytest.mark.parametrize("finish_running_first", [False, True])
def test_deleted_task_keeps_claims_until_last_completion(
    store: SqlAlchemyScheduledTaskStore, finish_running_first: bool
) -> None:
    task = _due_task(store, "delete_claims")
    now = task.next_run_at
    first = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
    )
    running = store.transition_starting_run(first, now=lambda: now, status="running")
    second = store.claim_scheduled_run(
        store.get(task.id),
        now=now + 3600,
        next_run_at=now + 7200,
        host_id=task.host_id,
        lease_seconds=120,
    )
    assert store.delete(task.id)
    assert not store.delete(task.id)
    assert store.get(task.id).state == "deleted"
    assert store.get(task.id).next_run_at is None
    assert store.update(task.id, state="active") is None
    assert store.list_due_tasks(now + 7200) == []
    assert len(store.list_runs(task.id)[0]) == 2

    def complete():
        result = store.update_run(running.id, status="succeeded", finished_at=now + 3720)
        assert result.status == "succeeded"

    def recover():
        result = store.transition_starting_run(
            second, now=lambda: now + 3720, status="failed", expired=True
        )
        assert result.status == "failed"

    first_finish, last_finish = (
        (complete, recover) if finish_running_first else (recover, complete)
    )
    first_finish()
    assert store.get(task.id).state == "deleted"
    assert len(store.list_runs(task.id)[0]) == 1
    last_finish()
    assert store.get(task.id) is None
    assert store.list_runs(task.id)[0] == []


def test_delete_racing_claim_preserves_any_claim_that_won(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    task = _due_task(store, "delete_race")
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=10)
        return store.claim_scheduled_run(
            task,
            now=task.next_run_at,
            next_run_at=task.next_run_at + 3600,
            host_id=task.host_id,
            lease_seconds=120,
        )

    def delete_task():
        barrier.wait(timeout=10)
        return store.delete(task.id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claiming = pool.submit(claim)
        deleting = pool.submit(delete_task)
        run = claiming.result(timeout=10)
        assert deleting.result(timeout=10)
    if run is None:
        assert store.get(task.id) is None
        assert store.list_runs(task.id)[0] == []
    else:
        assert store.get(task.id).state == "deleted"
        assert store.list_expired_starting_runs(task.next_run_at + 120) == [run]


def test_cursor_reset_commits_bounded_pages_and_can_resume(store, monkeypatch):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask
    from omnigent.db.enum_codecs import encode_scheduled_task_state
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(store, "_cleanup_batch_size", 2)
    tasks = []
    for workspace in (31, 32):
        with workspace_scope(workspace):
            for index in range(4):
                tasks.append(_due_task(store, f"reset-{index}"))
    with store._session_immediate("test_paused_cursor") as session:
        session.execute(
            update(SqlScheduledTask)
            .where(SqlScheduledTask.workspace_id == 32)
            .values(state=encode_scheduled_task_state("paused"))
        )
    original = sqlalchemy_store.run_write_transaction
    original_cursor_after = store._cursor_after
    cursor_bounds = []
    pages = 0

    def record_cursor(columns, cursor):
        cursor_bounds.append(cursor)
        return original_cursor_after(columns, cursor)

    monkeypatch.setattr(store, "_cursor_after", record_cursor)

    def fail_second_page(maker, operation, callback):
        nonlocal pages
        if operation == "reset_dispatch_cursor_page":
            pages += 1
            if pages == 2:
                raise RuntimeError("reset interrupted")
        return original(maker, operation, callback)

    monkeypatch.setattr(sqlalchemy_store, "run_write_transaction", fail_second_page)
    with pytest.raises(RuntimeError, match="reset interrupted"):
        store.reset_dispatch_cursors()
    remaining = []
    for task in tasks:
        with workspace_scope(task.workspace_id):
            remaining.append(store.get(task.id).next_run_at)
    assert remaining.count(None) == 2
    store.reset_dispatch_cursors()
    task_keys = sorted((task.next_run_at, task.workspace_id, task.id) for task in tasks)
    # Resume after committed pages, using the original timestamps even after
    # they are cleared. Each state starts its own scan from the beginning.
    assert cursor_bounds == [task_keys[3], task_keys[5], task_keys[7]]
    cursor_bounds.clear()
    store.reset_dispatch_cursors()
    assert cursor_bounds == []
    for task in tasks:
        with workspace_scope(task.workspace_id):
            assert store.get(task.id).next_run_at is None


def test_uninitialized_discovery_pages_across_workspaces(store):
    tasks = []
    for workspace in (31, 32):
        with workspace_scope(workspace):
            for seed in ("a", "b"):
                task = _due_task(store, seed)
                tasks.append(task)
            store.update(task.id, state="paused")
    store.reset_dispatch_cursors()
    cursor = None
    seen = []
    while page := store.list_uninitialized_tasks(after=cursor, limit=1):
        task = page[0]
        seen.append((task.workspace_id, task.id))
        cursor = (task.workspace_id, task.id)
        with workspace_scope(task.workspace_id):
            assert store.initialize_next_run_at(task, task.created_at + 3600)
    assert seen == sorted((task.workspace_id, task.id) for task in tasks[::2])
    assert store.list_uninitialized_tasks() == []


def test_deleted_task_purge_pages_are_bounded_and_leave_other_claims_free(store, monkeypatch):
    page = store._deleted_task_purge_batch_size
    deleted = _due_task(store, "purged")
    other = _due_task(store, "other")
    for index in range(2 * page + 5):
        store.create_run(_uid(f"purged-{index}"), deleted.id, "succeeded", index)
    assert store.delete(deleted.id, drain_history=False)
    assert len(store.list_runs(deleted.id)[0]) == page + 5
    claim = {"next_run_at": deleted.next_run_at + 3600, "host_id": None, "lease_seconds": 120}
    assert store.claim_scheduled_run(deleted, now=deleted.next_run_at, **claim) is None
    original = store._purge_deleted_task_page
    claimed = []

    def claim_between_pages(task_id, **kwargs):
        # Runs after a page commits, inside the draining delete below.
        if kwargs.get("after") is not None and not claimed:
            claimed.append(store.claim_scheduled_run(other, now=other.next_run_at, **claim))
        return original(task_id, **kwargs)

    monkeypatch.setattr(store, "_purge_deleted_task_page", claim_between_pages)
    assert not store.delete(deleted.id)
    assert claimed and claimed[0] is not None
    assert store.get(deleted.id) is None
    assert store.list_runs(deleted.id)[0] == []
    assert not store.delete(deleted.id)
    assert store.purge_deleted_tasks() is None
    assert len(store.list_runs(other.id)[0]) == 1


def test_deleted_task_purge_skips_a_task_another_replica_is_purging(store, db_uri):
    if make_url(db_uri).get_backend_name() not in ("postgresql", "mysql"):
        pytest.skip("row locks need PostgreSQL or MySQL (OMNIGENT_TEST_DB_URI)")
    page = store._deleted_task_purge_batch_size
    deleted = _due_task(store, "held")
    for index in range(page + 5):
        store.create_run(_uid(f"held-{index}"), deleted.id, "succeeded", index)
    # The delete itself purges one page; the rest stays for the replica holding the lock.
    assert store.delete(deleted.id, drain_history=False)
    assert len(store.list_runs(deleted.id)[0]) == 5
    engine = create_engine(db_uri)
    try:
        with Session(engine) as other_replica:
            # Another replica holds the task row while it purges a page.
            other_replica.get(
                SqlScheduledTask, (current_workspace_id(), deleted.id), with_for_update=True
            )
            purge = threading.Thread(target=store.purge_deleted_tasks)
            purge.start()
            purge.join(timeout=10)
            assert not purge.is_alive(), "the purge waited on another replica's row lock"
    finally:
        engine.dispose()
    assert len(store.list_runs(deleted.id)[0]) == 5
    assert not store.delete(deleted.id)
    assert store.get(deleted.id) is None
    assert store.list_runs(deleted.id)[0] == []


def test_interrupted_history_cleanup_resumes_without_losing_live_claim(store, monkeypatch):
    # Bounded retries must each make progress without purging an unfinished dispatch claim.
    monkeypatch.setattr(store, "_deleted_task_purge_batch_size", 2)
    with workspace_scope(31):
        task = _due_task(store, "cleanup")
        run = store.claim_scheduled_run(
            task,
            now=task.next_run_at,
            next_run_at=task.next_run_at + 3600,
            host_id=None,
            lease_seconds=120,
        )
        for index in range(7):
            store.create_run(_uid(f"old-{index}"), task.id, "succeeded", index)
        assert store.delete(task.id, drain_history=False)
        assert store.get(task.id).state == "deleted"
        assert len(store.list_runs(task.id)[0]) == 6
        assert store.get_run(run.id) == run
        assert not store.delete(task.id, drain_history=False)
        assert len(store.list_runs(task.id)[0]) == 4
        assert store.get_run(run.id) == run
        original = store._purge_deleted_task_page
        pages = 0

        def fail_second_page(task_id, **kwargs):
            nonlocal pages
            pages += 1
            if pages == 2:
                raise RuntimeError("cleanup interrupted")
            return original(task_id, **kwargs)

        monkeypatch.setattr(store, "_purge_deleted_task_page", fail_second_page)
        assert not store.delete(task.id)
        assert store.get(task.id).state == "deleted"
        assert len(store.list_runs(task.id)[0]) == 2
    # The background retry crosses workspace boundaries, but preserves the live run.
    cursor = None
    for _ in range(10):
        cursor = store.purge_deleted_tasks(after=cursor, limit=1)
        if cursor is None:
            break
    else:
        pytest.fail("Cleanup did not complete its scan")
    with workspace_scope(31):
        assert store.list_runs(task.id)[0] == [run]
        store.transition_starting_run(run, now=lambda: task.next_run_at, status="failed")
        assert store.get(task.id) is None


def test_dispatch_support_rejects_d1(store, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        store, "_engine", SimpleNamespace(dialect=SimpleNamespace(name="cloudflare_d1"))
    )
    with pytest.raises(NotImplementedError, match="multi-statement transactions"):
        store.check_dispatch_support()


@pytest.mark.parametrize("fired_at_present", [False, True])
def test_deleted_running_claim_expires_without_a_read(store, monkeypatch, fired_at_present):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    task = _due_task(store)
    scheduled = task.next_run_at
    fired = scheduled + 60
    run = store.claim_scheduled_run(
        task, now=fired, next_run_at=fired + 3600, host_id=None, lease_seconds=120
    )
    store.transition_starting_run(run, now=lambda: fired, status="running")
    if not fired_at_present:
        with store._session_immediate("test_missing_dispatch_time") as session:
            session.execute(
                update(SqlScheduledTaskRun)
                .where(SqlScheduledTaskRun.id == run.id)
                .values(fired_at=None)
            )
    age_from = fired if fired_at_present else scheduled
    monkeypatch.setattr(
        sqlalchemy_store, "now_epoch", lambda: age_from + STALE_RUN_MAX_AGE_SECONDS - 1
    )
    assert store.delete(task.id)
    assert store.list_runs(task.id)[0][0].status == "running"
    monkeypatch.setattr(
        sqlalchemy_store, "now_epoch", lambda: age_from + STALE_RUN_MAX_AGE_SECONDS
    )
    store.purge_deleted_tasks()
    failed = store.list_runs(task.id)[0][0]
    assert failed.status == "failed"
    assert failed.error_code == "incomplete"
    assert failed.finished_at == age_from + STALE_RUN_MAX_AGE_SECONDS
    assert store.update_run(run.id, status="succeeded", finished_at=failed.finished_at) is None
    cursor = None
    for _ in range(3):
        cursor = store.purge_deleted_tasks(after=cursor)
    assert store.get(task.id) is None
    assert store.list_runs(task.id)[0] == []


def test_deleted_cleanup_pages_past_live_claims_across_tasks(store, monkeypatch):
    monkeypatch.setattr(store, "_deleted_task_purge_batch_size", 2)
    retained = []
    for workspace in (31, 32):
        with workspace_scope(workspace):
            task = _due_task(store, "retained")
            for index in range(3):
                task = store.get(task.id)
                store.claim_scheduled_run(
                    task,
                    now=task.next_run_at,
                    next_run_at=task.next_run_at + 3600,
                    host_id=None,
                    lease_seconds=120,
                )
            for index in range(3):
                store.create_run(
                    _uid(f"finished-{index}"),
                    task.id,
                    "succeeded",
                    task.next_run_at + 7200 + index,
                )
            # Simulate an interruption just after committing the deletion marker.
            store.update(task.id, state="deleted")
            retained.append((workspace, task.id))
    cursor = None
    for _ in range(20):
        cursor = store.purge_deleted_tasks(after=cursor, limit=1)
        if cursor is None:
            break
    else:
        pytest.fail("Cleanup did not progress past retained claims")
    for workspace, task_id in retained:
        with workspace_scope(workspace):
            assert store.get(task_id).state == "deleted"
            runs, _ = store.list_runs(task_id)
            assert len(runs) == 3
            assert all(run.status == "starting" for run in runs)


@pytest.mark.parametrize(
    "limit, resume, retried_workspaces",
    [(1, False, [31]), (10, False, [31]), (1, True, [31, 31])],
)
def test_deleted_cleanup_passes_failing_task_and_retries_on_next_scan(
    store, monkeypatch, caplog, limit, resume, retried_workspaces
):
    tasks = []
    for workspace in (31, 32):
        with workspace_scope(workspace):
            task = _due_task(store, "deleted")
            store.update(task.id, state="deleted")
            tasks.append(task)
    cursor = None
    if resume:
        monkeypatch.setattr(store, "_deleted_task_purge_batch_size", 1)
        with workspace_scope(31):
            for index in range(2):
                store.create_run(_uid(f"history-{index}"), tasks[0].id, "succeeded", index)
        cursor = store.purge_deleted_tasks(limit=limit)
        assert cursor is not None and cursor[2] is not None
    original = store._purge_deleted_task_page
    failing = True
    attempted = []

    def purge(task_id, **kwargs):
        workspace = current_workspace_id()
        attempted.append(workspace)
        if workspace == 31 and failing:
            raise RuntimeError("cleanup unavailable for this task")
        return original(task_id, **kwargs)

    monkeypatch.setattr(store, "_purge_deleted_task_page", purge)
    for _ in range(3):
        cursor = store.purge_deleted_tasks(after=cursor, limit=limit)
        if cursor is None:
            break
    else:
        pytest.fail("Cleanup failed to advance past a failing task")
    assert attempted == [31, 32]
    assert tasks[0].id in caplog.text
    with workspace_scope(31):
        assert store.get(tasks[0].id).state == "deleted"
    with workspace_scope(32):
        assert store.get(tasks[1].id) is None
    failing = False
    for _ in range(3):
        cursor = store.purge_deleted_tasks(after=cursor, limit=limit)
        if cursor is None:
            break
    else:
        pytest.fail("Cleanup did not finish after the failure cleared")
    assert attempted[2:] == retried_workspaces
    with workspace_scope(31):
        assert store.get(tasks[0].id) is None


def test_final_claim_completes_schedule_and_schedule_edits_reopen_it(store):
    task = _due_task(store, "finishing")
    now = task.next_run_at
    assert store.claim_scheduled_run(
        task, now=now, next_run_at=None, host_id=task.host_id, lease_seconds=120
    )
    completed = store.get(task.id)
    assert (completed.state, completed.next_run_at, completed.updated_at) == (
        "completed",
        None,
        now,
    )
    assert store.list_uninitialized_tasks() == []
    assert store.list_due_tasks(now + 7200) == []
    assert store.update(task.id, prompt="edited").state == "completed"
    # Resuming re-evaluates the rule; this one still has future occurrences.
    resumed = store.update(task.id, state="active")
    assert resumed.state == "active" and resumed.next_run_at is not None

    exhausted = store.update(task.id, rrule="FREQ=HOURLY;UNTIL=20200101T000000Z")
    assert (exhausted.state, exhausted.next_run_at) == ("completed", None)
    assert store.update(task.id, state="active").state == "completed"
    assert store.update(task.id, state="paused").state == "paused"
    assert store.update(task.id, state="active").state == "completed"
    reopened = store.update(task.id, rrule="FREQ=DAILY")
    assert reopened.state == "active" and reopened.next_run_at is not None

    # A time zone edit also re-evaluates a completed schedule.
    store.update(task.id, rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=30")
    daily = store.get(task.id)
    assert store.claim_scheduled_run(
        daily, now=daily.next_run_at, next_run_at=None, host_id=task.host_id, lease_seconds=120
    )
    assert store.get(task.id).state == "completed"
    retimed = store.update(task.id, timezone="America/New_York")
    assert retimed.state == "active" and retimed.next_run_at not in (None, daily.next_run_at)

    # A schedule that has already ended is completed as soon as it is created.
    ended = store.create(
        _uid("ended_at_creation"),
        "ended",
        "prompt",
        "FREQ=HOURLY;UNTIL=20200101T000000Z",
        None,
        _uid("agent"),
        "UTC",
        host_id=_uid("host"),
    )
    assert (ended.state, ended.next_run_at) == ("completed", None)

    # Legacy timers never complete schedules; an edit returns the task to them.
    store.update(task.id, rrule="FREQ=HOURLY;UNTIL=20200101T000000Z")
    store.configure_dispatch(False)
    legacy = store.update(task.id, rrule="FREQ=DAILY")
    assert (legacy.state, legacy.next_run_at) == ("active", None)
    legacy = store.update(task.id, rrule="FREQ=HOURLY;UNTIL=20200101T000000Z")
    assert (legacy.state, legacy.next_run_at) == ("active", None)


def test_final_claim_of_recorded_occurrence_still_completes_schedule(store):
    from sqlalchemy import update

    from omnigent.db.db_models import SqlScheduledTask

    task = _due_task(store, "recorded_final")
    now = task.next_run_at
    run = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
    )
    # A stale cursor revisits the recorded occurrence, which is now the final one.
    with store._session_immediate("test_revisited_final_occurrence") as session:
        session.execute(
            update(SqlScheduledTask).where(SqlScheduledTask.id == task.id).values(next_run_at=now)
        )
    assert (
        store.claim_scheduled_run(
            store.get(task.id), now=now, next_run_at=None, host_id=task.host_id, lease_seconds=120
        )
        is None
    )
    completed = store.get(task.id)
    assert (completed.state, completed.next_run_at) == ("completed", None)
    assert store.list_runs(task.id)[0] == [run]


def test_schedule_completion_does_not_overwrite_edits_or_other_workspace(store, monkeypatch):
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    store.configure_dispatch(False)
    created = store.create(
        _uid("ended"),
        "ended",
        "prompt",
        "FREQ=HOURLY;UNTIL=20200101T000000Z",
        None,
        _uid("agent"),
        "UTC",
        host_id=_uid("host"),
    )
    store.configure_dispatch(True)
    snapshot = store.get(created.id)
    with workspace_scope(42):
        assert not store.complete_schedule(snapshot)
    store.update(created.id, prompt="edited")
    assert not store.complete_schedule(snapshot)
    edited = store.get(created.id)
    assert edited.state == "active"
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: edited.updated_at + 60)
    assert store.complete_schedule(edited)
    completed = store.get(created.id)
    assert (completed.state, completed.updated_at) == ("completed", edited.updated_at + 60)
    assert not store.complete_schedule(completed)


def _session_task(store: SqlAlchemyScheduledTaskStore, seed: str, **kwargs: Any):
    return store.create(
        scheduled_task_id=_uid(seed),
        name=seed,
        prompt="continue",
        rrule="FREQ=DAILY",
        user_id="bob@example.com",
        agent_id=_uid(f"ag_{seed}"),
        timezone="UTC",
        **kwargs,
    )


def test_adopting_a_session_pins_its_host_only_on_an_unpinned_task(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    unpinned = _session_task(store, "st_pin_none", session_mode="continue")
    assert (
        store.adopt_session(unpinned.id, _uid("c1"), snapshot=unpinned, host_id=_uid("h1"))
        == "adopted"
    )
    assert store.get(unpinned.id).host_id == _uid("h1")

    pinned = _session_task(store, "st_pin_kept", session_mode="continue", host_id=_uid("h0"))
    assert (
        store.adopt_session(pinned.id, _uid("c2"), snapshot=pinned, host_id=_uid("h1"))
        == "adopted"
    )
    assert store.get(pinned.id).host_id == _uid("h0")


def test_update_sets_and_clears_the_continued_session(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """Omitting ``session_id`` leaves it; ``None`` clears it."""
    task = _session_task(store, "st_continue")
    picked = store.update(task.id, session_mode="continue", session_id=_uid("conv_picked"))
    assert picked is not None
    assert (picked.session_mode, picked.session_id) == ("continue", _uid("conv_picked"))
    renamed = store.update(task.id, name="still continuing")
    assert renamed is not None and renamed.session_id == _uid("conv_picked")
    cleared = store.update(task.id, session_id=None)
    assert cleared is not None
    assert (cleared.session_mode, cleared.session_id) == ("continue", None)
    back_to_new = store.update(task.id, session_mode="new")
    assert back_to_new is not None and back_to_new.session_mode == "new"


def test_release_session_clears_only_the_session_it_was_given(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _session_task(store, "st_release", session_mode="continue")
    assert store.adopt_session(task.id, _uid("c1"), snapshot=task) == "adopted"
    before = store.get(task.id)

    # Another run replaced it, or the caller was looking at a stale id: no change.
    assert store.release_session(task.id, _uid("other")) is False
    assert store.get(task.id).session_id == _uid("c1")

    assert store.release_session(task.id, _uid("c1")) is True
    after = store.get(task.id)
    assert after.session_id is None
    # Housekeeping, not an edit: a firing compares updated_at with its own read.
    assert after.updated_at == before.updated_at
    assert store.release_session(task.id, _uid("c1")) is False
    assert store.release_session(_uid("missing"), _uid("c1")) is False

    # A released task takes a new session like a first run, from the firing's own
    # earlier read of the task.
    assert store.adopt_session(task.id, _uid("c2"), snapshot=before) == "adopted"

    # A deleted task releases nothing.
    store.delete(task.id)
    assert store.release_session(task.id, _uid("c2")) is False


def test_adopt_session_records_only_an_unchanged_continue_task_without_one(
    store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent run, pick or edit wins over the first run's session."""
    new_mode = _session_task(store, "st_adopt_new")
    assert store.adopt_session(new_mode.id, _uid("c1"), snapshot=new_mode) == "stale"
    assert store.get(new_mode.id).session_id is None

    continuing = _session_task(store, "st_adopt", session_mode="continue")
    snapshot = store.get(continuing.id)
    assert store.adopt_session(continuing.id, _uid("c1"), snapshot=snapshot) == "adopted"
    adopted = store.get(continuing.id)
    assert adopted.session_id == _uid("c1")
    # A second first run from the same snapshot finds the session already recorded.
    assert store.adopt_session(continuing.id, _uid("c2"), snapshot=snapshot) == "taken"
    assert store.get(continuing.id).session_id == _uid("c1")

    # An edit in the same second as the snapshot is still caught, for every
    # setting the session was created with and keeps. The clock is frozen so
    # updated_at cannot tell the edit apart.
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: 1_800_000_000)
    for name, value in (
        ("workspace", "/elsewhere"),
        ("base_branch", "HEAD"),
        ("model_override", "claude-opus"),
        ("reasoning_effort", "high"),
        ("permission_mode", "acceptEdits"),
        ("mcp_services", ("github",)),
        # The first session starts muted or not by this, so a change makes it stale.
        ("notifications", False),
        ("project_id", _uid("proj")),
    ):
        edited = _session_task(store, f"st_adopt_edit_{name}", session_mode="continue")
        store.update(edited.id, name="renamed")
        before_edit = store.get(edited.id)
        store.update(edited.id, **{name: value})
        assert store.get(edited.id).updated_at == before_edit.updated_at, name
        assert store.adopt_session(edited.id, _uid(f"c3{name}"), snapshot=before_edit) == (
            "stale"
        ), name
        assert store.get(edited.id).session_id is None, name

    store.delete(continuing.id)
    assert store.adopt_session(continuing.id, _uid("c4"), snapshot=adopted) == "stale"


def test_an_executor_records_succeeded_for_a_prompt_delivered_into_a_session(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _due_task(store)
    now = task.next_run_at
    run = store.claim_scheduled_run(
        task, now=now, next_run_at=now + 3600, host_id=task.host_id, lease_seconds=120
    )
    delivered = store.transition_starting_run(
        run, now=lambda: now + 30, status="succeeded", conversation_id=_uid("c1")
    )
    assert (delivered.status, delivered.conversation_id) == ("succeeded", _uid("c1"))
    assert delivered.finished_at == now + 30
    assert delivered.lease_expires_at is None


@pytest.mark.parametrize("state", ["active", "paused"])
@pytest.mark.parametrize(
    "latest_status, conversation_id",
    [("failed", _uid("session")), ("starting", None), ("running", None), ("succeeded", None)],
    ids=["linked-failure", "starting", "running", "succeeded"],
)
def test_inbox_failures_latest_run_and_session_dedup(store, state, latest_status, conversation_id):
    task = _session_task(store, "inbox", state=state)
    run_id = _uid("inbox-failure")
    store.create_run(
        run_id=run_id,
        scheduled_task_id=task.id,
        status="failed",
        scheduled_at=100,
        finished_at=101,
        error_code="host_offline",
        error="private error must not be returned",
    )
    failures, cursor = store.list_inbox_failures(owner_user_id=task.user_id)
    assert cursor is None
    assert [item.run_id for item in failures] == [run_id]
    assert failures[0].error_code == "host_offline"
    assert not hasattr(failures[0], "error")
    assert not hasattr(failures[0], "prompt")

    # Each newer state independently replaces the visible sessionless failure.
    store.create_run(
        run_id=_uid("latest"),
        scheduled_task_id=task.id,
        status=latest_status,
        scheduled_at=200,
        conversation_id=conversation_id,
    )
    assert store.list_inbox_failures(owner_user_id=task.user_id) == ([], None)


def test_inbox_failures_pages_examined_tasks_and_scopes_owner_workspace_generation(store):
    from omnigent.db.account_authority import account_authority_scope
    from omnigent.db.db_models import SqlScheduledTask

    tasks = [_session_task(store, f"inbox-page-{i}") for i in range(4)]
    for task in tasks:
        store.create_run(
            run_id=_uid(task.id),
            scheduled_task_id=task.id,
            status="failed",
            scheduled_at=100,
            error_code="no_online_host",
        )
    ordered = sorted(tasks, key=lambda task: (task.created_at, task.id), reverse=True)
    with store._session("test_inbox_scope") as session:
        session.get(SqlScheduledTask, (0, ordered[0].id)).state = 3  # deleted, retained history
        session.get(SqlScheduledTask, (0, ordered[1].id)).account_generation = "old"
    # Post-page filtering must still advance through empty pages.
    first, cursor = store.list_inbox_failures(owner_user_id=tasks[0].user_id, limit=1)
    assert first == [] and cursor is not None
    with account_authority_scope(tasks[0].user_id, "current"):
        second, next_cursor = store.list_inbox_failures(
            owner_user_id=tasks[0].user_id,
            generation="current",
            check_generation=True,
            after=cursor,
            limit=1,
        )
    assert second == [] and next_cursor is not None and next_cursor != cursor
    remaining, final = store.list_inbox_failures(
        owner_user_id=tasks[0].user_id,
        after=next_cursor,
        limit=2,
    )
    assert [item.task_id for item in remaining] == [task.id for task in ordered[2:]]
    assert final is None
    assert store.list_inbox_failures(owner_user_id="someone-else") == ([], None)
    assert store.list_inbox_failures(owner_user_id=None) == ([], None)
    with store._session("test_matching_inbox_scope") as session:
        session.get(SqlScheduledTask, (0, ordered[2].id)).account_generation = "current"
        session.get(SqlScheduledTask, (0, ordered[3].id)).user_id = None
    with account_authority_scope(tasks[0].user_id, "current"):
        matching, _ = store.list_inbox_failures(
            owner_user_id=tasks[0].user_id, generation="current", check_generation=True
        )
    assert [item.task_id for item in matching] == [ordered[2].id]
    local, _ = store.list_inbox_failures(owner_user_id=None)
    assert [item.task_id for item in local] == [ordered[3].id]
    with workspace_scope(99):
        assert store.list_inbox_failures(owner_user_id=tasks[0].user_id) == ([], None)
    # A team's task is no person's: neither its creator's nor the local user's.
    with store._session("test_team_inbox_scope") as session:
        for task in ordered:
            session.get(SqlScheduledTask, (0, task.id)).owner_team = "team"
    assert store.list_inbox_failures(owner_user_id=tasks[0].user_id) == ([], None)
    assert store.list_inbox_failures(owner_user_id=None) == ([], None)


@pytest.mark.parametrize("task_count", [1, 10, 100])
def test_inbox_query_plans_use_bounded_task_and_run_indexes(store, task_count):
    from sqlalchemy import event

    tasks = [_session_task(store, f"inbox-plan-{index}") for index in range(task_count)]
    for task in tasks:
        store.create_run(
            run_id=_uid(f"plan-run-{task.id}"),
            scheduled_task_id=task.id,
            scheduled_at=100,
            status="failed",
        )
    ordered = sorted(tasks, key=lambda task: (task.created_at, task.id), reverse=True)
    queries = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        for after in (None, (ordered[0].created_at + 1, ordered[0].id)):
            failures, cursor = store.list_inbox_failures(
                owner_user_id=ordered[0].user_id, after=after, limit=task_count
            )
            assert [failure.task_id for failure in failures] == [task.id for task in ordered]
            assert cursor is None
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)
    assert len(queries) == 4
    assert all("LIMIT" in statement for statement, _ in queries)
    if store._engine.dialect.name != "sqlite":
        return
    with store._engine.connect() as connection:
        for statement, parameters in queries:
            plan = str(
                connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
            )
            index = (
                "ix_scheduled_task_runs_scheduled_task_id"
                if "FROM scheduled_task_runs" in statement
                else "ix_scheduled_tasks_user_scope"
            )
            assert index in plan
            assert "SEARCH" in plan and "TEMP B-TREE" not in plan
            assert "LIMIT" in statement
            if index == "ix_scheduled_task_runs_scheduled_task_id":
                assert statement.count("LIMIT") == task_count
                assert plan.count(index) == task_count


def test_inbox_failures_reuse_batched_newest_runs_for_skipped_retries(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import _LATEST_RUN_CLASSES

    tasks = [
        store.update(_due_task(store, f"inbox-retry-{index}").id, max_retries=1)
        for index in range(3)
    ]
    failed_ids = set()
    for task in tasks:
        failed_ids.add(_failed_claim(store, task).id)
        store.update(task.id, max_retries=0)

    def read_failures() -> None:
        failures, cursor = store.list_inbox_failures(owner_user_id=None)
        assert {failure.run_id for failure in failures} == failed_ids
        assert cursor is None

    reads = _bounded_run_reads(store, read_failures)
    assert len(reads) == 1 + len(tasks)
    assert reads[0][0].count("LIMIT") == len(tasks)
    _assert_seeks(reads[0][1], "ix_scheduled_task_runs_scheduled_task_id", "scheduled_task_id=?")
    for statement, plan in reads[1:]:
        assert statement.count("LIMIT") == len(_LATEST_RUN_CLASSES) + 1
        _assert_seeks(
            plan,
            "ix_scheduled_task_runs_task_status",
            "scheduled_task_id=?",
            "status=?",
            "trigger_kind=?",
        )


@pytest.mark.parametrize("returned_owner", ["OWNER", "owner ", "ownér"])
def test_inbox_rechecks_exact_owner_before_reading_runs(store, monkeypatch, returned_owner):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    # Simulate rows already matched by a case/accent-insensitive SQL collation.
    candidate = SimpleNamespace(id=_uid("candidate"), created_at=100, user_id=returned_owner)
    session = MagicMock()
    session.execute.return_value.all.return_value = [candidate, candidate]
    session_context = MagicMock()
    session_context.return_value.__enter__.return_value = session
    monkeypatch.setattr(store, "_session", session_context)
    assert store.list_inbox_failures(owner_user_id="owner", limit=1) == (
        [],
        (candidate.created_at, candidate.id),
    )
    assert session.execute.call_count == 1  # Rejected owners never trigger run reads.


def test_inbox_mysql_deep_page_seeks_to_cursor(store):
    import re

    from sqlalchemy import event, insert

    from omnigent.db.db_models import SqlScheduledTask

    if store._engine.dialect.name != "mysql":
        pytest.skip("MySQL execution-plan regression")
    with store._engine.begin() as connection:
        connection.execute(
            insert(SqlScheduledTask),
            [
                {
                    "id": f"{index:032x}",
                    "workspace_id": 0,
                    "user_id": "plan-owner",
                    "name": "Report",
                    "prompt": "Report",
                    "rrule": "FREQ=DAILY",
                    "agent_id": _uid("agent"),
                    "created_at": index // 10,
                }
                for index in range(10_000)
            ],
        )
        connection.exec_driver_sql("ANALYZE TABLE scheduled_tasks").all()
    plans = []

    def explain(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT scheduled_tasks."):
            plans.append(
                conn.exec_driver_sql("EXPLAIN ANALYZE " + statement, parameters).scalar_one()
            )

    event.listen(store._engine, "before_cursor_execute", explain)
    try:
        failures, cursor = store.list_inbox_failures(
            owner_user_id="plan-owner", after=(100, f"{1005:032x}"), limit=50
        )
    finally:
        event.remove(store._engine, "before_cursor_execute", explain)
    assert failures == [] and cursor == (95, f"{955:032x}")
    assert len(plans) == 1
    assert "Index range scan" in plans[0] and "ix_scheduled_tasks_user_scope" in plans[0]
    examined = [
        float(value) for value in re.findall(r"actual time=[^)]*? rows=([\d.]+)", plans[0])
    ]
    assert examined and max(examined) <= 51, plans[0]


@pytest.mark.parametrize(
    ("days_later", "expected"),
    [
        (2, (int(datetime(2026, 11, 21, 9, tzinfo=UTC).timestamp()), "active")),
        (3, (None, "completed")),
    ],
)
def test_a_schedule_anchor_keeps_count_from_the_anchor(
    store: SqlAlchemyScheduledTaskStore,
    monkeypatch: pytest.MonkeyPatch,
    days_later: int,
    expected: tuple[int | None, str],
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    store.configure_dispatch(True)
    anchor = int(datetime(2026, 11, 18, 12, tzinfo=UTC).timestamp())
    # Runs on the 19th, 20th and 21st when anchored on the 18th.
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: anchor + days_later * 86400)
    task = store.create(
        scheduled_task_id=_uid(f"st_anchor_{days_later}"),
        name="copy",
        prompt="p",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0;COUNT=3",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        schedule_anchor=anchor,
    )
    assert task.created_at == anchor
    # Only the occurrences left after now remain; none, once COUNT is used up.
    assert (task.next_run_at, task.state) == expected


# ── Timers ──────────────────────────────────────────────────────────────────

_TIMER_FIRST_RUN = 1_800_000_000


def _timer(
    store: SqlAlchemyScheduledTaskStore,
    seed: str = "timer",
    *,
    repeat: bool = False,
    interval: int = 60,
    first_run_at: int = _TIMER_FIRST_RUN,
    host_id: str | None = None,
):
    """Save a ``sys_timer_set`` timer whose first firing is *first_run_at*, as its route does."""
    store.configure_dispatch(True)
    task = store.create(
        scheduled_task_id=_uid(seed),
        name="Timer",
        prompt=f"[System: timer {_uid(seed)} fired]",
        rrule=timer_rule(interval, repeat=repeat),
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
        session_mode="continue",
        session_id=_uid("conv"),
        host_id=host_id,
        first_run_at=first_run_at,
        kind="timer",
        schedule_anchor=first_run_at - interval,
    )
    return store.get(task.id)


def _claim_timer(store: SqlAlchemyScheduledTaskStore, task):
    """Claim a timer's due firing as the scheduler's poll would."""
    assert task.next_run_at is not None
    return store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=next_scheduled_time(task, task.next_run_at),
        host_id=None,
        lease_seconds=120,
    )


@pytest.mark.parametrize("repeat", [False, True], ids=["one_shot", "repeating"])
def test_a_timer_keeps_the_first_run_its_route_chose(
    store: SqlAlchemyScheduledTaskStore, repeat: bool
) -> None:
    """A firing already due when the row is written still fires, instead of being skipped."""
    # A zero-second timer whose write lands after its first run time.
    task = _timer(store, repeat=repeat, first_run_at=1)
    assert (task.kind, task.state, task.next_run_at) == ("timer", "active", 1)
    assert store.list_due_tasks(2) == [task]


@pytest.mark.parametrize(
    "overrides",
    [{"session_id": None}, {"session_mode": "new", "session_id": None}, {"first_run_at": None}],
    ids=["no_session", "new_session", "no_first_run"],
)
def test_create_refuses_a_timer_without_its_session_or_first_run(
    store: SqlAlchemyScheduledTaskStore, overrides: dict[str, Any]
) -> None:
    fields: dict[str, Any] = {
        **_reminder_fields(kind="timer", rrule=timer_rule(60, repeat=True)),
        "first_run_at": _TIMER_FIRST_RUN,
        **overrides,
    }
    with pytest.raises(ValueError, match="a timer needs"):
        store.create(scheduled_task_id=_uid("st_bad_timer"), **fields)
    assert store.list() == []


@pytest.mark.parametrize("status", ["succeeded", "failed", "skipped"])
def test_a_spent_one_shot_timer_is_removed_once_its_run_finishes(
    store: SqlAlchemyScheduledTaskStore, status: str
) -> None:
    """However its only firing ends, even before delivery commits, the timer leaves nothing."""
    timer = _timer(store)
    run = _claim_timer(store, timer)
    store.transition_starting_run(
        run,
        now=lambda: _TIMER_FIRST_RUN,
        status=status,
        conversation_id=_uid("conv") if status == "succeeded" else None,
    )
    assert store.get(timer.id) is None
    assert store.list_runs(timer.id)[0] == []


def test_a_timer_firing_is_handed_back_only_under_its_live_lease(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _timer(store, "moved")
    new_host = _uid("new-host")
    run = _claim_timer(store, task)
    assert run is not None and run.lease_expires_at is not None
    claimed = store.get(task.id)
    # Once the lease ran out, recovery owns the run, so a late hand-back changes nothing.
    expired = run.lease_expires_at
    assert store.hand_back_timer_firing(run, now=lambda: expired, host_id=new_host) is None
    assert store.get(task.id) == claimed
    assert [stored.status for stored in store.list_runs(task.id)[0]] == ["starting"]
    handed = store.hand_back_timer_firing(run, now=lambda: _TIMER_FIRST_RUN, host_id=new_host)
    assert handed is not None
    assert (handed.status, handed.error_code) == ("skipped", "timer_host_moved")
    # The one-shot is active again on the new host, due a second later than it was.
    reopened = store.get(task.id)
    assert (reopened.state, reopened.host_id, reopened.next_run_at) == (
        "active",
        new_host,
        _TIMER_FIRST_RUN + 1,
    )


@pytest.mark.parametrize(
    ("due_at", "expected_next_run_at"),
    [(_TIMER_FIRST_RUN + 30, _TIMER_FIRST_RUN + 30), (None, _TIMER_FIRST_RUN + 1)],
    ids=["given_due_time", "default_due_time"],
)
def test_a_timer_firing_can_be_handed_back_to_the_workspace_route(
    store: SqlAlchemyScheduledTaskStore, due_at: int | None, expected_next_run_at: int
) -> None:
    """A firing goes back to the workspace's default route (no host), due at *due_at*."""
    task = _timer(store, "workspace-route", host_id=_uid("sandbox-host"))
    run = _claim_timer(store, task)
    assert run is not None
    handed = store.hand_back_timer_firing(
        run, now=lambda: _TIMER_FIRST_RUN, host_id=None, due_at=due_at
    )
    assert handed is not None
    assert (handed.status, handed.error_code) == ("skipped", "timer_host_moved")
    reopened = store.get(task.id)
    assert (reopened.state, reopened.host_id, reopened.next_run_at) == (
        "active",
        None,
        expected_next_run_at,
    )


def test_a_timer_firing_is_deferred_only_under_its_live_lease(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _timer(store, "unreachable-owner")
    run = _claim_timer(store, task)
    assert run is not None and run.lease_expires_at is not None
    claimed = store.get(task.id)
    retry_at = _TIMER_FIRST_RUN + 120
    deferral = {
        "retry_at": retry_at,
        "deadline": _TIMER_FIRST_RUN + DEFERRED_START_DEADLINE_S,
        "error": "Could not act as the timer's owner.",
        "error_code": "owner_identity_unavailable",
    }
    # Once the lease ran out, recovery owns the run, so a late deferral changes nothing.
    expired = run.lease_expires_at
    assert store.defer_timer_firing(run, now=lambda: expired, **deferral) is None
    assert store.get(task.id) == claimed
    assert [stored.status for stored in store.list_runs(task.id)[0]] == ["starting"]
    deferred = store.defer_timer_firing(run, now=lambda: _TIMER_FIRST_RUN, **deferral)
    assert deferred is not None
    assert (deferred.status, deferred.error_code) == ("skipped", "owner_identity_unavailable")
    # The one-shot keeps its host and is due again at the retry time.
    reopened = store.get(task.id)
    assert (reopened.state, reopened.host_id, reopened.next_run_at) == (
        "active",
        claimed.host_id,
        retry_at,
    )
    # The firing is already deferred, so a second deferral finds nothing to change.
    assert store.defer_timer_firing(run, now=lambda: _TIMER_FIRST_RUN, **deferral) is None


def test_a_deferred_timer_is_due_at_least_a_second_after_the_commit(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _timer(store, "past-retry")
    run = _claim_timer(store, task)
    assert run is not None
    claimed = store.get(task.id)
    deferral = {
        "retry_at": _TIMER_FIRST_RUN + 30,
        "deadline": _TIMER_FIRST_RUN + 60,
        "error": "Could not act as the timer's owner.",
        "error_code": "owner_identity_unavailable",
    }
    # The retry was chosen within the deadline, but by the commit the clock reached it, and
    # a second later is past it: nothing is written, and the run is left to fail.
    kept = store.defer_timer_firing(run, now=lambda: _TIMER_FIRST_RUN + 60, **deferral)
    assert kept is not None and kept.status == "starting"
    assert store.get(task.id) == claimed
    assert [stored.status for stored in store.list_runs(task.id)[0]] == ["starting"]
    # Committed sooner, a retry time already past still gets its own trigger key, a second
    # after the commit.
    deferred = store.defer_timer_firing(run, now=lambda: _TIMER_FIRST_RUN + 45, **deferral)
    assert deferred is not None and deferred.status == "skipped"
    assert store.get(task.id).next_run_at == _TIMER_FIRST_RUN + 46


def test_a_timer_cancelled_before_its_deferred_firing_stays_removed(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task = _timer(store, "cancelled-owner")
    run = _claim_timer(store, task)
    assert run is not None
    store.delete(task.id)
    deferred = store.defer_timer_firing(
        run,
        now=lambda: _TIMER_FIRST_RUN,
        retry_at=_TIMER_FIRST_RUN + 120,
        deadline=_TIMER_FIRST_RUN + DEFERRED_START_DEADLINE_S,
        error="Could not act as the timer's owner.",
        error_code="owner_identity_unavailable",
    )
    assert deferred is not None
    assert (deferred.status, deferred.error_code) == ("skipped", "timer_cancelled")
    assert store.get(task.id) is None


def test_a_timer_claims_one_firing_at_a_time(store: SqlAlchemyScheduledTaskStore) -> None:
    timer = _timer(store, repeat=True, interval=5)
    first = _claim_timer(store, timer)
    due = store.get(timer.id)
    # The next tick comes due while the first firing is still on its way.
    assert _claim_timer(store, due) is None
    assert store.get(timer.id) == due
    assert [run.id for run in store.list_runs(timer.id)[0]] == [first.id]
    store.transition_starting_run(first, now=lambda: first.fired_at, status="failed")
    # A failed tick leaves a repeating timer active for the next one.
    assert store.get(timer.id).state == "active"
    second = _claim_timer(store, due)
    assert second is not None
    assert [run.id for run in store.list_runs(timer.id)[0]] == [second.id]


def test_a_timer_claim_cleans_up_a_bounded_number_of_runs(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """However long a timer's history, one claim reads and deletes at most two of its runs."""
    from sqlalchemy import event

    timer = _timer(store, repeat=True, interval=5)
    for index in range(4):
        store.create_run(
            run_id=_uid(f"old-run-{index}"),
            scheduled_task_id=timer.id,
            status="succeeded",
            scheduled_at=index,
            finished_at=index,
        )
    queries = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT") and "LIMIT" in statement:
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        run = _claim_timer(store, timer)
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)
    assert run is not None
    # The two newest went; a later claim deletes the next ones.
    assert {kept.id for kept in store.list_runs(timer.id)[0]} == {
        _uid("old-run-0"),
        _uid("old-run-1"),
        run.id,
    }
    if store._engine.dialect.name != "sqlite":
        return
    [(statement, parameters)] = [query for query in queries if "scheduled_task_runs" in query[0]]
    with store._engine.connect() as connection:
        plan = str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all())
    # The read walks the task-history index in order, so its limit bounds what it examines.
    assert "ix_scheduled_task_runs_scheduled_task_id" in plan and "SEARCH" in plan, plan
    assert "TEMP B-TREE" not in plan, plan


def test_listing_one_kind_reads_only_its_rows_through_the_kind_index(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    """However many timers an owner has, the Automations list never examines them."""
    from sqlalchemy import event

    automation = store.create(
        scheduled_task_id=_uid("st_plan_automation"),
        **_reminder_fields(kind="automation", rrule="FREQ=DAILY"),
    )
    reminder = store.create(scheduled_task_id=_uid("st_kinds_reminder"), **_reminder_fields())
    timer = _timer(store, "st_plan_timer", repeat=True)
    queries = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", capture)
    try:
        listed = store.list(owner_user_id="u", kinds=("automation",))
    finally:
        event.remove(store._engine, "before_cursor_execute", capture)
    assert [task.id for task in listed] == [automation.id]
    assert {task.id for task in store.list(owner_user_id="u")} == {
        automation.id,
        reminder.id,
        timer.id,
    }
    [(statement, parameters)] = queries
    if store._engine.dialect.name != "sqlite":
        return
    with store._engine.connect() as connection:
        plan = str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all())
    assert "ix_scheduled_tasks_kind_scope" in plan and "SEARCH" in plan, plan
    assert "TEMP B-TREE" not in plan, plan


def test_inbox_failures_never_list_timers(store: SqlAlchemyScheduledTaskStore) -> None:
    automation = store.create(
        scheduled_task_id=_uid("inbox-automation"),
        name="nightly",
        prompt="continue",
        rrule="FREQ=DAILY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    # Set after the automation, so it is the newer task.
    timer = _timer(store, repeat=True, first_run_at=int(datetime.now(UTC).timestamp()) + 3600)
    for task in (automation, timer):
        store.create_run(
            run_id=_uid(f"{task.id}-failure"),
            scheduled_task_id=task.id,
            status="failed",
            scheduled_at=100,
            finished_at=101,
            error_code="owner_identity_unavailable",
        )
    failures, no_cursor = store.list_inbox_failures(owner_user_id="u")
    assert [failure.task_id for failure in failures] == [automation.id]
    assert no_cursor is None
    # The timer still takes its page slot, so a page never scans past its limit.
    first, cursor = store.list_inbox_failures(owner_user_id="u", limit=1)
    assert first == [] and cursor is not None
    rest, last_cursor = store.list_inbox_failures(owner_user_id="u", after=cursor, limit=1)
    assert [failure.task_id for failure in rest] == [automation.id]
    assert last_cursor is None


# Guards the failed-run read behind the first-start cap: newest first, bounded, every trigger
# kind, by an index seek; a reviewer would miss a kind filter, an unordered limit or a walk of
# every run because each query text still looks right.
def test_list_failed_runs_seeks_the_task_status_index(
    store: SqlAlchemyScheduledTaskStore, db_uri: str
) -> None:
    from sqlalchemy import event, update

    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.db.enum_codecs import SCHEDULED_TASK_RUN_TRIGGER_KIND
    from omnigent.db.utils import get_or_create_engine

    task_id = _uid("st_failed")
    store.create(
        scheduled_task_id=task_id,
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    engine = get_or_create_engine(db_uri)
    runs = [("failed", "retry"), ("skipped", "schedule"), ("failed", "retry")]
    runs += [("failed", "retry"), ("succeeded", "schedule"), ("failed", "schedule")]
    for index, (status, kind) in enumerate(runs):
        run = store.create_run(
            run_id=_uid(f"sr_{index}"),
            scheduled_task_id=task_id,
            status=status,
            scheduled_at=100 * (index + 1),
            error=f"error {index}",
        )
        with engine.begin() as conn:
            conn.execute(
                update(SqlScheduledTaskRun)
                .where(SqlScheduledTaskRun.id == run.id)
                .values(trigger_kind=SCHEDULED_TASK_RUN_TRIGGER_KIND[kind])
            )
    plans: list[str] = []

    def explain(conn: Any, _cursor: Any, statement: str, params: Any, *_args: Any) -> None:
        if "FROM scheduled_task_runs" in statement and "EXPLAIN" not in statement:
            rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params).fetchall()
            plans.extend(str(row[-1]) for row in rows)

    # EXPLAIN QUERY PLAN is SQLite's plan syntax.
    sqlite = engine.dialect.name == "sqlite"
    if sqlite:
        event.listen(engine, "before_cursor_execute", explain)
    try:
        failed = store.list_failed_runs(task_id, limit=3)
    finally:
        if sqlite:
            event.remove(engine, "before_cursor_execute", explain)
    assert [run.error for run in failed] == ["error 5", "error 3", "error 2"]
    if sqlite:
        assert plans and all("ix_scheduled_task_runs_task_status" in plan for plan in plans)
        assert not any("TEMP B-TREE" in plan for plan in plans), plans
    assert len(store.list_failed_runs(task_id, limit=10)) == 4


# Guards that the in-flight read examines one page: a full page of stale runs answers busy and
# clears a page, so the next read goes ahead; a reviewer would miss it because LIMIT 1 after a
# time filter looks bounded.
def test_a_full_page_of_stale_running_runs_is_busy_once_then_cleared(
    store: SqlAlchemyScheduledTaskStore,
) -> None:
    task_id = _uid("st_inflight")
    store.create(
        scheduled_task_id=task_id,
        name="n",
        prompt="p",
        rrule="FREQ=MINUTELY",
        user_id="u",
        agent_id=_uid("ag"),
        timezone="UTC",
    )
    conversation_id = _uid("conv")
    for index in range(25):
        store.create_run(
            run_id=_uid(f"sr_{index}"),
            scheduled_task_id=task_id,
            status="running",
            scheduled_at=100 + index,
            conversation_id=conversation_id,
            fired_at=100 + index,
        )
    assert store.get_in_flight_run_for_conversation(conversation_id, running_since=1000)
    assert store.get_in_flight_run_for_conversation(conversation_id, running_since=1000) is None


# ── Automations that keep failing to start ──────────────────────────────────


@pytest.fixture()
def exact_times(store: SqlAlchemyScheduledTaskStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Create tasks at a fixed time, so every due time is exact."""
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    store.configure_dispatch(True)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: 1_800_000_000)


def _recurring(
    store: SqlAlchemyScheduledTaskStore, rrule: str = "FREQ=MINUTELY;INTERVAL=2", **kwargs: Any
):
    task = store.create(_uid("recurring"), "t", "p", rrule, "u", _uid("ag"), "UTC", **kwargs)
    return store.get(task.id)


def _claim_next(store: SqlAlchemyScheduledTaskStore, task_id: str, *, late: int = 0):
    """Claim the task's next occurrence *late* seconds after it is due, as a poll would."""
    task = store.get(task_id)
    now = task.next_run_at + late
    return store.claim_scheduled_run(
        task,
        now=now,
        next_run_at=next_scheduled_time(task, now),
        host_id=None,
        lease_seconds=600,
    )


def _start(
    store: SqlAlchemyScheduledTaskStore,
    task_id: str,
    status: str = "failed",
    error_code: str | None = "launch_failed",
    *,
    run: Any = None,
    after: int = 30,
    error: str | None = None,
):
    """Record how a claimed *run*, by default the task's next one, started *after* seconds."""
    run = run or _claim_next(store, task_id)
    return store.transition_starting_run(
        run,
        now=lambda: run.fired_at + after,
        status=status,
        error=error,
        error_code=error_code,
        conversation_id=_uid("conv") if status == "succeeded" else None,
        retryable=True,
        failure_backoff=True,
    )


def _claim_pending(store: SqlAlchemyScheduledTaskStore, run: Any, now: int):
    return store.claim_pending_run(run, now=now, lease_seconds=600)[1]


def _claim_run_now(store: SqlAlchemyScheduledTaskStore, task_id: str, now: int):
    task, key = store.get(task_id), f"manual:{now}"
    request = store.request_manual_run(task, now=now, trigger_key=key, host_id=None)
    return _claim_pending(store, request, now)


def _send_prompt(store: SqlAlchemyScheduledTaskStore, run: Any):
    """Record that the run's prompt is leaving its executor."""
    return store.renew_starting_run(
        run.id, now=lambda: run.fired_at + 5, lease_seconds=600, dispatching=True
    )


# A sandbox run saves its prompt before its sandbox starts, and has still failed to start.
@pytest.mark.parametrize(
    "error_code", ["launch_failed", "sandbox_registration_timeout", "runner_start_failed"]
)
def test_a_failing_schedule_slows_to_four_hours_and_keeps_going(
    store, exact_times, error_code
) -> None:
    task = _recurring(store)
    runs = [
        _start(
            store,
            task.id,
            error_code=error_code,
            error="no runner",
            run=_send_prompt(store, _claim_next(store, task.id)),
        )
        for _ in range(12)
    ]
    gaps = [later.scheduled_at - run.scheduled_at for run, later in itertools.pairwise(runs)]
    # A wait starts when the failure is recorded, 30 s in, and ends on the two-minute grid.
    assert gaps == [120, 120, 360, 720, 1320, 2520, 4920, 9720, 14520, 14520, 14520]
    assert store.get(task.id).state == "active"
    assert [run.error for run in runs[1:3]] == [
        "no runner",
        "no runner. The last 3 scheduled runs failed to start, so the next one waits longer. "
        "Use Run now to try sooner.",
    ]


@pytest.mark.parametrize("error_code", sorted(PAUSING_STARTUP_ERROR_CODES))
def test_a_cause_only_a_person_can_clear_pauses_after_five_failures_and_an_hour(
    store, exact_times, error_code
) -> None:
    task = _recurring(store)
    runs = [_start(store, task.id, error_code=error_code, error="it is gone.") for _ in range(7)]
    # The fifth failure comes 20 minutes in; the seventh is the first past an hour.
    assert [run.paused_task for run in runs] == [False] * 6 + [True]
    assert runs[-1].error == (
        "it is gone. Paused because the last 7 scheduled runs failed to start. "
        "Once this is fixed, resume the automation."
    )
    paused = store.get(task.id)
    assert (paused.state, paused.next_run_at) == ("paused", None)


def test_a_first_failure_recorded_a_day_late_does_not_bring_the_pause_forward(
    store, exact_times
) -> None:
    task = _recurring(store, "FREQ=MINUTELY;INTERVAL=10")
    overdue = _claim_next(store, task.id, late=86400)
    _start(store, task.id, error_code="host_not_found", run=overdue)
    # The fifth failure comes 50 minutes after the first one.
    runs = [_start(store, task.id, error_code="host_not_found") for _ in range(4)]
    assert not any(run.paused_task for run in runs)


def test_the_fifth_daily_failure_pauses_and_drops_the_run_queued_behind_it(
    store, exact_times
) -> None:
    task = _recurring(store, "FREQ=DAILY", overlap_mode="queue")
    for _ in range(4):
        assert not _start(store, task.id, error_code="host_not_found").paused_task
    fifth = _claim_next(store, task.id)
    current = store.get(task.id)
    due = current.next_run_at
    queued = store.queue_overlapping_occurrence(
        current, now=due, next_run_at=due + 86400, host_id=None
    )
    assert _start(store, task.id, error_code="host_not_found", run=fifth).paused_task
    assert store.get_run(queued.id).error_code == "task_paused"


def test_a_run_claimed_before_the_owners_edit_does_not_pause_the_task(
    store, exact_times, monkeypatch
) -> None:
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    task = _recurring(store, "FREQ=DAILY")
    for _ in range(4):
        _start(store, task.id, error_code="host_not_found")
    run = _claim_next(store, task.id)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: run.fired_at + 10)
    store.update(task.id, workspace="/fixed")
    assert not _start(store, task.id, error_code="host_not_found", run=run).paused_task
    assert store.get(task.id).state == "active"


@pytest.mark.parametrize("status", ["succeeded", "running", "failed"])
def test_a_run_that_started_ends_the_count(store, exact_times, status) -> None:
    task = _recurring(store)
    for _ in range(2):
        _start(store, task.id)
    run = _send_prompt(store, _claim_next(store, task.id))
    if status == "failed":
        # It started, and its turn failed later.
        _start(store, task.id, "running", None, run=run)
        store.update_run(run.id, status="failed", finished_at=run.fired_at + 60)
    else:
        _start(store, task.id, status, None, run=run)
    for _ in range(2):
        last = _start(store, task.id)
    assert store.get(task.id).next_run_at == last.scheduled_at + 120


@pytest.mark.parametrize("between", ["skipped", "run_now", "retry"])
def test_other_failed_runs_neither_count_nor_end_the_count(store, exact_times, between) -> None:
    task = _recurring(store, max_retries=1)
    for next_gap in (120, 120, 360):
        run = _start(store, task.id)
        next_run_at = store.get(task.id).next_run_at
        assert next_run_at == run.scheduled_at + next_gap
        if between == "skipped":
            _start(store, task.id, "skipped", "session_awaiting_answer")
            continue
        if between == "run_now":
            other = _claim_run_now(store, task.id, run.scheduled_at + 40)
        else:
            [retry] = _pending_retries(store, task.id)
            other = _claim_pending(store, retry, retry.scheduled_at)
        _start(store, task.id, run=other)
        assert store.get(task.id).next_run_at == next_run_at


@pytest.mark.parametrize("status", ["running", "failed"])
def test_run_now_ends_the_wait_only_if_it_starts(store, exact_times, status) -> None:
    task = _recurring(store)
    for _ in range(3):
        last = _start(store, task.id)
    waiting = store.get(task.id).next_run_at
    _start(store, task.id, status, run=_claim_run_now(store, task.id, last.scheduled_at + 40))
    usual = last.scheduled_at + 120
    assert store.get(task.id).next_run_at == (usual if status == "running" else waiting)


def test_a_run_that_starts_leaves_an_occurrence_already_due_in_place(store, exact_times) -> None:
    task = _recurring(store)
    due = task.next_run_at
    _start(store, task.id, "running", run=_claim_run_now(store, task.id, due - 60), after=150)
    assert store.get(task.id).next_run_at == due


def test_a_later_run_that_starts_ends_the_wait_a_slower_one_set(store, exact_times) -> None:
    task = _recurring(store)
    for _ in range(2):
        _start(store, task.id)
    slow, later = _claim_next(store, task.id), _claim_next(store, task.id)
    _start(store, task.id, run=slow, after=150)
    assert store.get(task.id).next_run_at == slow.scheduled_at + 480
    _start(store, task.id, "running", run=later, after=60)
    assert store.get(task.id).next_run_at == later.scheduled_at + 120


# The second rule's last occurrence, 08:08, falls inside the wait.
@pytest.mark.parametrize(
    ("rrule", "next_gap"),
    [("FREQ=HOURLY", 3600), ("FREQ=MINUTELY;INTERVAL=2;UNTIL=20270115T080800Z", 120)],
)
def test_a_wait_shorter_than_the_schedule_or_past_its_end_changes_nothing(
    store, exact_times, rrule, next_gap
) -> None:
    task = _recurring(store, rrule)
    for _ in range(3):
        last = _start(store, task.id)
    assert store.get(task.id).next_run_at == last.scheduled_at + next_gap
    assert last.error is None


def test_a_failure_is_recorded_even_if_its_wait_cannot_be_worked_out(
    store, exact_times, monkeypatch
) -> None:
    from omnigent.server.scheduled.rrule import RRuleSearchError
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    task = _recurring(store)
    for _ in range(2):
        _start(store, task.id)
    run = _claim_next(store, task.id)

    def out_of_time(*_args: Any) -> int:
        raise RRuleSearchError("limit")

    monkeypatch.setattr(sqlalchemy_store, "next_scheduled_time", out_of_time)
    assert _start(store, task.id, run=run).status == "failed"
    assert store.get(task.id).next_run_at == run.scheduled_at + 120


@pytest.mark.parametrize("bounded", [False, True])
def test_inbox_failures_limits_and_empty_store(store, bounded):
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    with serving_features({Feature.BOUNDED_STORE_READS_P2} if bounded else set()):
        for limit in (0, 101):
            with pytest.raises(ValueError, match="limit must be between 1 and 100"):
                store.list_inbox_failures(owner_user_id="owner", limit=limit)
        assert store.list_inbox_failures(owner_user_id="owner") == ([], None)


@pytest.mark.parametrize("linked", [False, True])
def test_inbox_failures_dense_exclusions_and_tied_cursors(store, linked):
    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.db.enum_codecs import (
        encode_scheduled_task_kind,
        encode_scheduled_task_run_status,
        encode_scheduled_task_state,
    )
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    ws = current_workspace_id()
    excluded = (_uid("hidden-a"), _uid("hidden-b"))
    # Both the internal 100-row scan and the public cursor split ties. Deleted
    # tasks, timers and previous generations cost slots only on the public page.
    task_ids = [f"{1000 - index:032x}" for index in range(194)]
    visible = task_ids[150:]
    filtered = {visible[0], visible[1], visible[2], visible[10]}
    tasks = [
        {
            "workspace_id": ws,
            "id": task_id,
            "user_id": "owner",
            "agent_id": excluded[index % 2] if index < 150 else _uid("visible"),
            "name": f"task-{index}",
            "prompt": "continue",
            "rrule": "FREQ=DAILY",
            "created_at": 200 if index < 150 else 100,
            "state": encode_scheduled_task_state(
                "deleted" if task_id in (visible[0], visible[10]) else "active"
            ),
            "kind": encode_scheduled_task_kind("timer" if task_id == visible[1] else "automation"),
            "account_generation": "old" if task_id == visible[2] else "current",
        }
        for index, task_id in enumerate(task_ids)
    ]
    runs = [
        {
            "workspace_id": ws,
            "id": _uid(task_id),
            "scheduled_task_id": task_id,
            "conversation_id": _uid("linked") if linked else None,
            "status": encode_scheduled_task_run_status("failed"),
            "scheduled_at": 300 + index,
            "finished_at": 400 + index,
            "error_code": "host_offline",
        }
        for index, task_id in enumerate(task_ids)
    ]
    # A reused task id with a newer run catches missing workspace filters on either read.
    with store._engine.begin() as conn:
        conn.execute(sa.insert(SqlScheduledTask), tasks)
        conn.execute(sa.insert(SqlScheduledTaskRun), runs)
        conn.execute(
            sa.insert(SqlScheduledTask), dict(tasks[-1], workspace_id=ws + 1, created_at=500)
        )
        conn.execute(
            sa.insert(SqlScheduledTaskRun),
            dict(
                runs[-1],
                workspace_id=ws + 1,
                id=_uid("foreign"),
                scheduled_at=600,
                finished_at=601,
            ),
        )

    def read_page(bounded, after=None, limit=11):
        with serving_features({Feature.BOUNDED_STORE_READS_P2} if bounded else set()):
            return store.list_inbox_failures(
                owner_user_id="owner",
                exclude_agent_ids=frozenset(excluded),
                generation="current",
                check_generation=True,
                after=after,
                limit=limit,
            )

    assert read_page(False, limit=3) == read_page(True, limit=3) == ([], (100, visible[2]))
    after = None
    for start in range(0, len(visible), 11):
        page = visible[start : start + 11]
        expected = read_page(False, after)
        failures, cursor = expected
        expected_ids = [_uid(task_id) for task_id in page if task_id not in filtered]
        assert [failure.run_id for failure in failures] == ([] if linked else expected_ids)
        assert cursor == ((100, page[-1]) if page[-1] != visible[-1] else None)
        assert read_page(True, after) == expected
        after = cursor

    with workspace_scope(ws + 1):
        expected = read_page(False)
        assert [failure.run_id for failure in expected[0]] == ([] if linked else [_uid("foreign")])
        assert expected[1] is None
        assert read_page(True) == expected


def test_inbox_failures_preserve_reasons_and_timestamps(store):
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    for state, code, conversation in (
        ("active", "agent_reported_blocked", _uid("linked")),
        ("paused", "host_not_found", None),
        ("active", "host_offline", None),
    ):
        task = _session_task(store, code, state=state)
        store.create_run(
            run_id=_uid(task.id),
            scheduled_task_id=task.id,
            status="failed",
            scheduled_at=100,
            finished_at=101 if conversation else None,
            conversation_id=conversation,
            error_code=code,
            error=f"detail for {code}",
        )

    with serving_features(set()) as active:
        expected = store.list_inbox_failures(owner_user_id=task.user_id)
        assert expected[1] is None
        assert {item.error_code: item.reason for item in expected[0]} == {
            "agent_reported_blocked": "detail for agent_reported_blocked",
            "host_not_found": "detail for host_not_found",
            "host_offline": None,
        }
        active.add(Feature.BOUNDED_STORE_READS_P2)
        assert store.list_inbox_failures(owner_user_id=task.user_id) == expected


@pytest.mark.parametrize("bounded", [False, True])
def test_inbox_failures_sql_budget_and_index_plans(store, bounded):
    from sqlalchemy.dialects import mysql

    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    tasks = [_session_task(store, f"inbox-budget-{index}") for index in range(5)]
    newest, hidden, _, boundary, _ = sorted(
        tasks, key=lambda row: (row.created_at, row.id), reverse=True
    )
    for task in tasks:
        store.create_run(_uid(task.id), task.id, "succeeded", 100)
    captured = []

    def capture(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().startswith("SELECT"):
            captured.append((statement, params, context.compiled.statement))

    engine = store._engine
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        with serving_features({Feature.BOUNDED_STORE_READS_P2} if bounded else set()):
            with recorded_statements(engines=[engine]) as statements:
                result = store.list_inbox_failures(
                    owner_user_id=newest.user_id,
                    exclude_agent_ids=frozenset({hidden.agent_id}),
                    after=(newest.created_at, newest.id),
                    limit=2,
                )
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)

    assert result == ([], (boundary.created_at, boundary.id))
    (task_sql, task_params, task_stmt), (run_sql, run_params, _) = captured
    setup = ["PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"]
    if engine.dialect.name != "sqlite":
        setup = []
    assert statements == [*setup, task_sql, *(setup if bounded else []), run_sql]
    assert "FROM scheduled_tasks" in task_sql and "LIMIT" in task_sql
    assert "FROM scheduled_task_runs" in run_sql and run_sql.count("LIMIT") == 2
    mysql_sql = str(task_stmt.compile(dialect=mysql.dialect()))
    if bounded:
        assert "NOT IN" not in task_sql and "NOT IN" not in mysql_sql
        assert "FORCE INDEX (ix_scheduled_tasks_user_scope)" in mysql_sql
    else:
        assert "agent_id NOT IN" in task_sql and "agent_id NOT IN" in mysql_sql
        assert "FORCE INDEX" not in task_sql and "FORCE INDEX" not in mysql_sql
    _assert_sqlite_seeks(store, [(task_sql, task_params)], "ix_scheduled_tasks_user_scope")
    _assert_sqlite_seeks(
        store, [(run_sql, run_params)], "ix_scheduled_task_runs_scheduled_task_id"
    )


def test_inbox_failures_multiple_scans_in_warmed_single_connection_pool(db_uri, monkeypatch):
    from omnigent.db import utils as db_utils
    from omnigent.db.utils import create_small_pool_engine, shared_read_scope
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    try:
        with monkeypatch.context() as patch:
            patch.setitem(db_utils._engine_cache, db_utils.normalize_database_url(db_uri), engine)
            store = SqlAlchemyScheduledTaskStore(db_uri)
        assert store._engine is engine
        visible = [_session_task(store, f"pool-visible-{i}") for i in range(2)]
        task = max(visible, key=lambda row: (row.created_at, row.id))
        hidden = _uid("pool-hidden")
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlScheduledTask),
                [
                    {
                        "id": _uid(f"pool-{index}"),
                        "user_id": task.user_id,
                        "name": "excluded",
                        "agent_id": hidden,
                        "rrule": "FREQ=DAILY",
                        "prompt": "continue",
                        "created_at": task.created_at + 1,
                    }
                    for index in range(101)
                ],
            )

        with serving_features(set()) as active, shared_read_scope():
            assert store.get(task.id) is not None
            assert engine.pool.checkedout() == 1
            excluded = frozenset({hidden})
            expected = store.list_inbox_failures(
                owner_user_id=task.user_id, exclude_agent_ids=excluded, limit=1
            )
            assert expected == ([], (task.created_at, task.id))
            active.add(Feature.BOUNDED_STORE_READS_P2)
            with _task_selects(store) as scans:
                assert (
                    store.list_inbox_failures(
                        owner_user_id=task.user_id, exclude_agent_ids=excluded, limit=1
                    )
                    == expected
                )
            assert len(scans) == 2
            assert engine.pool.checkedout() == 0
            assert store.get(task.id) is not None
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("status", ["succeeded", "failed"])
def test_inbox_failures_d1_chunks_newest_runs_within_raw_bind_limit(monkeypatch, status):
    import sqlite3
    from contextlib import closing

    import httpx
    import respx
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db import utils as db_utils
    from omnigent.db.db_models import SqlScheduledTaskRun
    from omnigent.db.enum_codecs import encode_scheduled_task_run_status
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    base = "http://d1.test/db"
    monkeypatch.setenv("CF_D1_BASE_URL", base)
    uri = "cloudflare_d1://acct:token@db"
    run_binds = []

    # Keep D1's SQL compiler and binary codecs. Only the HTTP endpoint runs locally.
    def raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql, params = body["sql"], body.get("params") or []
        assert len(params) <= 100, sql
        if "FROM scheduled_task_runs" in sql:
            run_binds.append(len(params))
        columns, rows = [], []
        if sql.strip().split()[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}:
            cursor = backing.execute(sql, params)
            if cursor.description:
                columns = [column[0] for column in cursor.description]
                rows = cursor.fetchall()
        result = {"results": {"columns": columns, "rows": rows}, "meta": {}, "success": True}
        return httpx.Response(200, json={"success": True, "result": [result]})

    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):
        router.post(f"{base}/raw").mock(side_effect=raw)
        engine = create_engine(uri)
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            with monkeypatch.context() as patch:
                patch.setitem(db_utils._engine_cache, uri, engine)
                store = SqlAlchemyScheduledTaskStore(uri)
            SqlScheduledTask.__table__.create(engine)
            SqlScheduledTaskRun.__table__.create(engine)
            task_ids = [_uid(f"d1-task-{index}") for index in range(30)]
            with engine.begin() as conn:
                for index, task_id in enumerate(task_ids):
                    conn.execute(
                        sa.insert(SqlScheduledTask).values(
                            id=task_id,
                            user_id="owner",
                            agent_id=_uid("visible"),
                            name="daily",
                            prompt="continue",
                            rrule="FREQ=DAILY",
                            created_at=100 - index,
                        )
                    )
                    conn.execute(
                        sa.insert(SqlScheduledTaskRun).values(
                            id=_uid(task_id),
                            scheduled_task_id=task_id,
                            status=encode_scheduled_task_run_status(status),
                            scheduled_at=100,
                        )
                    )

            with serving_features(set()) as active:
                expected = store.list_inbox_failures(owner_user_id="owner", limit=30)
                expected_ids = task_ids if status == "failed" else []
                assert [failure.task_id for failure in expected[0]] == expected_ids
                assert expected[1] is None
                assert run_binds == [90]
                run_binds.clear()
                active.add(Feature.BOUNDED_STORE_READS_P2)
                assert store.list_inbox_failures(owner_user_id="owner", limit=30) == expected
                assert run_binds == [75, 15]
        finally:
            engine.dispose()
