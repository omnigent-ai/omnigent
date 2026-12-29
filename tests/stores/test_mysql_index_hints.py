"""Store reads that MySQL could serve from a workspace's whole primary range name their index.

Each read is compiled for MySQL from the statement the test database ran, so a SQLite
run checks the hints too and a MySQL run executes them against the real indexes.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlScheduledTask, SqlScheduledTaskRun, current_workspace_id
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.scheduled_task_store import sqlalchemy_store as scheduled
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

_HINT = re.compile(r"FROM (\w+) FORCE INDEX \((\w+)\)")


def _hints(statements: list[str]) -> list[tuple[str, str]]:
    return [hint for statement in statements for hint in _HINT.findall(statement)]


@contextmanager
def _mysql_reads(engine: sa.Engine) -> Iterator[list[str]]:
    """The reads a block runs, compiled for MySQL; no other dialect renders their hints."""
    statements: list[str] = []

    def record(*args: Any) -> None:
        compiled = args[4].compiled
        if compiled is None or not isinstance(compiled.statement, sa.sql.Select):
            return
        statement = str(compiled.statement.compile(dialect=mysql.dialect()))
        if "FORCE INDEX" in statement:
            for dialect in (sqlite.dialect(), postgresql.dialect()):
                assert "FORCE INDEX" not in str(compiled.statement.compile(dialect=dialect))
        statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


def test_agent_reads_name_their_index(db_uri: str) -> None:
    """Name lookups seek the name index; listings seek the owner indexes from their cursor."""
    store = SqlAlchemyAgentStore(db_uri)
    with _mysql_reads(store._engine) as reads:
        store.create(uuid.uuid4().hex, "reviewer", "reviewer/hash")
    assert ("agents", "ix_agents_name") in _hints(reads)
    with _mysql_reads(store._engine) as reads:
        assert store.get_by_name("reviewer") is not None
    assert _hints(reads) == [("agents", "ix_agents_name")]

    store.create(uuid.uuid4().hex, "writer", "writer/hash")
    first = store.list(limit=1)
    with _mysql_reads(store._engine) as reads:
        assert len(store.list(limit=1, after=first.last_id).data) == 1
    assert _hints(reads) == [("agents", "PRIMARY"), ("agents", "ix_agents_kind_owner_created")]

    owner = "owner@example.test"
    for name in ("first", "second"):
        agent_id = uuid.uuid4().hex
        store.create_user_agent(agent_id, name, f"{agent_id}/hash", owner)
    first = store.list_user_agents(owner, limit=1)
    with _mysql_reads(store._engine) as reads:
        assert len(store.list_user_agents(owner, limit=1, after=first.last_id).data) == 1
    assert _hints(reads) == [("agents", "PRIMARY"), ("agents", "ix_agents_kind_owner_created")]

    # A project filter seeks the owner-project index instead.
    with _mysql_reads(store._engine) as reads:
        assert store.list_project_agents(owner, uuid.uuid4().hex).data == []
    assert _hints(reads) == [("agents", "ix_agents_owner_project_created")]
    store.set_factory_available(lambda _owner: True)
    with _mysql_reads(store._engine) as reads:
        assert len(store.list_user_agents(owner).data) == 2
    assert _hints(reads) == [("agents", "ix_agents_owner_project_created")] * 2


def test_scheduled_task_listings_name_their_index(db_uri: str) -> None:
    """A workspace listing walks the primary key, an owner's its own index, boot the due index."""
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.create(
        scheduled_task_id=uuid.uuid4().hex,
        name="nightly",
        prompt="continue",
        rrule="FREQ=DAILY",
        user_id="owner@example.test",
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
    )
    with _mysql_reads(store._engine) as reads:
        assert len(store.list()) == 1
    assert _hints(reads) == [("scheduled_tasks", "PRIMARY")]
    with _mysql_reads(store._engine) as reads:
        assert len(store.list(owner_user_id="owner@example.test")) == 1
    assert _hints(reads) == [("scheduled_tasks", "ix_scheduled_tasks_user_scope")]
    with _mysql_reads(store._engine) as reads:
        assert len(store.list_active_all_workspaces()) == 1
    assert _hints(reads)
    assert set(_hints(reads)) == {("scheduled_tasks", "ix_scheduled_tasks_due")}


def test_task_run_reads_by_status_seek_the_task_status_index(db_uri: str) -> None:
    """Each read of one task's runs by status seeks the (task, status, kind) index."""
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task = store.create(
        scheduled_task_id=uuid.uuid4().hex,
        name="nightly",
        prompt="continue",
        rrule="FREQ=DAILY",
        user_id="owner@example.test",
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
    )
    workspace_id = current_workspace_id()
    seek = ("scheduled_task_runs", "ix_scheduled_task_runs_task_status")
    with Session(store._engine) as session:
        row = session.get(SqlScheduledTask, (workspace_id, task.id))
        assert row is not None
        reads_by_status = [
            lambda: scheduled._waiting_retry(session, row),
            lambda: scheduled._fail_stale_runs(session, row, 0),
            lambda: scheduled._has_unfinished_run(session, workspace_id, task.id, 0),
            lambda: scheduled._has_queued_run(session, workspace_id, task.id),
            lambda: scheduled._drop_queued_run(session, row, 0, "task_paused"),
        ]
        for read in reads_by_status:
            with _mysql_reads(store._engine) as reads:
                read()
            run_hints = [hint for hint in _hints(reads) if hint[0] == "scheduled_task_runs"]
            assert run_hints and set(run_hints) == {seek}

        # A later occurrence is one bounded seek per status, not an IN list.
        run = SqlScheduledTaskRun(
            workspace_id=workspace_id,
            scheduled_task_id=task.id,
            trigger_key="schedule:100",
            scheduled_at=100,
        )
        with _mysql_reads(store._engine) as reads:
            assert not scheduled._has_later_occurrence(session, run)
        assert _hints(reads) == [seek] * len(scheduled._NOT_SKIPPED_STATUSES)
        assert not any("status IN" in statement for statement in reads)
        session.rollback()


def test_newest_run_reads_name_their_index() -> None:
    """The newest run seeks the task's run index; the newest of one status and kind, its own."""

    def compiled(*where: Any) -> str:
        return str(scheduled._newest_run(0, "task", *where).compile(dialect=mysql.dialect()))

    assert _hints([compiled()]) == [
        ("scheduled_task_runs", "ix_scheduled_task_runs_scheduled_task_id")
    ]
    filtered = compiled(
        SqlScheduledTaskRun.status == 1, SqlScheduledTaskRun.trigger_kind.is_(None)
    )
    assert _hints([filtered]) == [("scheduled_task_runs", "ix_scheduled_task_runs_task_status")]


def test_side_chat_listing_seeks_the_parent_index(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    with _mysql_reads(store._engine) as reads:
        assert store.list_side_chat_ids(uuid.uuid4().hex, limit=2) == []
    assert _hints(reads) == [
        ("omnigent_conversation_metadata", "ix_conversation_metadata_side_chat_parent_id")
    ]


def test_host_reads_name_their_index(db_uri: str) -> None:
    """A lookup by owner and name seeks the unique key; reaper scans seek their slot index."""
    store = HostStore(db_uri)
    with _mysql_reads(store._engine) as reads:
        store.upsert_on_connect(uuid.uuid4().hex, "laptop", "alice@example.test")
    by_name = [
        read
        for read in reads
        if "FROM hosts" in read and "hosts.user_id = " in read and "hosts.name = " in read
    ]
    assert len(by_name) == 2
    assert all("FORCE INDEX (uq_hosts_workspace_user_id_name)" in read for read in by_name)

    with _mysql_reads(store._engine) as reads:
        assert store.list_current_managed_sandbox_hosts_page(after=None, limit=10) == []
        assert store.list_terminating_managed_sandbox_hosts_page(after=None, limit=10) == []
    assert _hints(reads) == [
        ("hosts", "ix_hosts_sandbox_scan"),
        ("hosts", "ix_hosts_terminating_sandbox_scan"),
    ]
