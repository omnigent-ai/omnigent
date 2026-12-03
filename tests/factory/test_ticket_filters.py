"""Write-through filter projections and the locked, generation-based fill."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from typing import Any

import pytest
from sqlalchemy import select, update

from omnigent.db.db_models import SqlProject, SqlProjectTicket, workspace_scope
from omnigent.entities import Project
from omnigent.factory import ticket_store
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.session_ids import UUID_SESSION_IDS
from omnigent.factory.ticket_kinds import is_kind_id, project_kinds
from omnigent.factory.ticket_store import (
    FILTER_BACKFILL_BATCH,
    TICKET_FILTER_GENERATION,
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    encode_ticket_filter_readiness,
    move_locked_ticket,
    owner_filter_id,
    ticket_filters_ready,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore, encode_config
from tests._helpers.statements import recorded_statements

OWNER = "owner@example.test"
ACTOR = EventActor(user_id=OWNER)
ROLE = "a" * 32


@pytest.fixture
def tickets(db_uri: str) -> SqlAlchemyProjectTicketStore:
    return SqlAlchemyProjectTicketStore(db_uri)


@pytest.fixture
def project(db_uri: str) -> str:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=OWNER, changes={"enabled": True}
    )
    return project_id


def _create(
    tickets: SqlAlchemyProjectTicketStore,
    project: str,
    labels: list[dict[str, str]],
    *,
    requested_by: str = OWNER,
) -> str:
    return tickets.create_ticket(
        project,
        title="Work",
        description="",
        stage_id="open",
        actor=ACTOR,
        requested_by=requested_by,
        labels=labels,
    ).id


def _columns(tickets: SqlAlchemyProjectTicketStore, project: str, ticket: str) -> tuple[Any, ...]:
    with tickets._session("inspect_ticket_filters") as session:
        return tuple(
            session.execute(
                select(
                    SqlProjectTicket.owner_id, SqlProjectTicket.assignee_id, SqlProjectTicket.kind
                ).where(
                    SqlProjectTicket.workspace_id == ticket_store.current_workspace_id(),
                    SqlProjectTicket.project_id == project,
                    SqlProjectTicket.id == ticket,
                )
            ).one()
        )


def _fill(tickets: SqlAlchemyProjectTicketStore, project: str, **kwargs: Any) -> Any:
    return tickets.backfill_filter_columns(
        project, enabled=lambda: True, enabled_for=lambda owner: True, **kwargs
    )


@pytest.mark.parametrize(
    "writer,kind,expected",
    [
        (writer, kind, expected)
        for writer in ("create", "update", "edit", "move")
        for kind, expected in (("bug", "bug"), ("customer_note", None), ("none", "none"))
    ]
    + [("create", kind, None) for kind in ("private prose", "Bug", "a" * 65)],
)
def test_every_writer_only_projects_allowlisted_kinds(
    tickets: SqlAlchemyProjectTicketStore,
    project: str,
    writer: str,
    kind: str,
    expected: str | None,
) -> None:
    if kind == "none":
        with tickets._session_immediate("configure_literal_kind") as session:
            row = session.get(SqlProject, (0, project))
            row.config = encode_config(
                {
                    "factory": {
                        "enabled": True,
                        "kinds": [{"id": "none", "name": "None"}],
                        "ticket_filters_ready": TICKET_FILTER_GENERATION + 1,
                    }
                }
            )
    labels = [{"key": "kind", "value": kind}, {"key": "assignee", "value": f"identity:{ROLE}"}]
    requested_by = {"bug": "BuildBot", "customer_note": "buildbot", "none": "none"}.get(
        kind, OWNER.upper()
    )
    ticket = _create(
        tickets,
        project,
        labels if writer == "create" else [],
        requested_by=requested_by,
    )
    if kind == "none" and writer != "create":
        with tickets._session_immediate("seed_old_literal_projection") as session:
            session.execute(update(SqlProjectTicket).values(owner_id=None, kind=None))
    if writer == "update":
        tickets.update_ticket(project, ticket, actor=ACTOR, labels=labels)
    elif writer == "edit":
        tickets.edit_ticket(
            project, ticket, actor=ACTOR, edit=lambda *args: TicketChange(labels=labels)
        )
    elif writer == "move":
        with tickets._session_immediate("move_ticket") as session:
            row = session.get(SqlProjectTicket, (0, project, ticket), with_for_update=True)
            assert row is not None
            row.labels = labels
            move_locked_ticket(
                session,
                row,
                "done",
                latest_update="Done",
                payload={},
                actor=ACTOR,
                session_ids=UUID_SESSION_IDS,
            )
    assert _columns(tickets, project, ticket) == (
        requested_by,
        ROLE,
        expected,
    )
    assert tickets.get_ticket(project, ticket).labels == labels
    if kind == "none":
        filled = _fill(tickets, project)
        assert filled.ready and filled.updated == 0
        with tickets._session("inspect_preserved_generation") as session:
            config = ticket_store.project_entity(session.get(SqlProject, (0, project))).config
        assert config["factory"]["ticket_filters_ready"] == TICKET_FILTER_GENERATION + 1


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        ("", None),
        ("none", "none"),
        ("NONE", "NONE"),
        ("BuildBot", "BuildBot"),
        ("buildbot", "buildbot"),
        ("Équipe", "Équipe"),
        ("équipe", "équipe"),
        (OWNER.upper(), OWNER.upper()),
        ("none@example.test", "none@example.test"),
    ],
)
def test_owner_filter_id_preserves_canonical_identity(
    value: str | None, expected: str | None
) -> None:
    assert owner_filter_id(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("bug", True),
        ("none", True),
        ("Bug", False),
        ("", False),
        ("a" * 64, True),
        ("a" * 65, False),
    ],
)
def test_kind_id_requires_valid_syntax(value: str, expected: bool) -> None:
    assert is_kind_id(value) is expected


@pytest.mark.parametrize(
    "assignee", ["", "Role name", "person@example.test", ROLE, f"identity:{'Z' * 32}"]
)
def test_removing_labels_clears_columns_and_person_assignees_have_no_role(
    tickets: SqlAlchemyProjectTicketStore, project: str, assignee: str
) -> None:
    ticket = _create(
        tickets,
        project,
        [{"key": "kind", "value": "fix"}, {"key": "assignee", "value": f"identity:{ROLE}"}],
    )
    tickets.update_ticket(
        project, ticket, actor=ACTOR, labels=[{"key": "assignee", "value": assignee}]
    )
    assert _columns(tickets, project, ticket) == (OWNER, None, None)


@pytest.mark.parametrize("unlisted_kind", ["bug", "none"])
def test_custom_kind_list_is_used_by_writer_and_fill(
    tickets: SqlAlchemyProjectTicketStore, project: str, unlisted_kind: str
) -> None:
    with tickets._session_immediate("custom_kinds") as session:
        row = session.get(SqlProject, (0, project))
        row.config = (
            '{"factory":{"enabled":true,"kinds":[{"id":"incident","name":"Incident"},'
            '{"id":"private prose","name":"Legacy"}]}}'
        )
    ticket = _create(tickets, project, [{"key": "kind", "value": "incident"}])
    assert _columns(tickets, project, ticket)[2] == "incident"
    tickets.update_ticket(
        project, ticket, actor=ACTOR, labels=[{"key": "kind", "value": unlisted_kind}]
    )
    assert _columns(tickets, project, ticket)[2] is None
    assert project_kinds({"factory": {"kinds": ["incident", "private prose", 1]}}) == {"incident"}
    assert project_kinds({"factory": {"kinds": "bug"}}) == set()
    assert (
        project_kinds({"factory": {"kinds": [{"name": "bug"}, {"id": 1}, {"id": "Bug"}]}}) == set()
    )
    custom = _create(tickets, project, [{"key": "kind", "value": "incident"}])
    with tickets._session_immediate("seed_stale_custom_kind") as session:
        session.execute(update(SqlProjectTicket).values(kind="stale"))
    _fill(tickets, project)
    assert _columns(tickets, project, ticket)[2] is None
    assert _columns(tickets, project, custom)[2] == "incident"


@pytest.mark.parametrize("labels", [[], [{"key": "kind", "value": "bug"}]])
def test_projection_write_avoids_extra_flush_and_unused_project_read(
    tickets: SqlAlchemyProjectTicketStore, project: str, labels: list[dict[str, str]]
) -> None:
    ticket = _create(tickets, project, [])
    with recorded_statements(engines=[tickets._engine]) as statements:
        tickets.update_ticket(project, ticket, actor=ACTOR, title="Updated", labels=labels)
    assert sum(statement.startswith("UPDATE project_tickets") for statement in statements) == 1
    project_reads = [statement for statement in statements if "FROM projects" in statement]
    assert len(project_reads) == bool(labels)
    assert _columns(tickets, project, ticket) == (OWNER, None, "bug" if labels else None)


@pytest.mark.parametrize(
    "kind,expected",
    [("feature", "feature"), ("off_list_id", None), ("customer prose", None), ("none", "none")],
)
def test_fill_repairs_populated_stale_values_and_keeps_labels(
    tickets: SqlAlchemyProjectTicketStore, project: str, kind: str, expected: str | None
) -> None:
    if kind == "none":
        with tickets._session_immediate("configure_fill_literal_kind") as session:
            row = session.get(SqlProject, (0, project))
            row.config = encode_config({"factory": {"enabled": True, "kinds": ["none"]}})
    labels = [{"key": "kind", "value": kind}, {"key": "assignee", "value": f"identity:{ROLE}"}]
    requested_by = {"feature": "BuildBot", "off_list_id": "buildbot", "none": "none"}.get(
        kind, "Équipe"
    )
    ticket = _create(tickets, project, labels, requested_by=requested_by)
    before = tickets.get_ticket(project, ticket)
    with tickets._session_immediate("seed_stale_projection") as session:
        session.execute(
            update(SqlProjectTicket).values(
                owner_id=None if kind == "none" else "old",
                assignee_id="b" * 32,
                kind=None if kind == "none" else "old",
            )
        )
    result = _fill(tickets, project)
    assert result.ready and result.updated == 1
    assert _columns(tickets, project, ticket) == (
        requested_by,
        ROLE,
        expected,
    )
    assert tickets.get_ticket(project, ticket) == before
    assert _fill(tickets, project).updated == 0
    with tickets._session("inspect_generation") as session:
        row = session.get(SqlProject, (0, project))
        assert ticket_filters_ready(ticket_store.project_entity(row).config)
        assert (
            ticket_store.project_entity(row).config["factory"]["ticket_filters_ready"]
            == TICKET_FILTER_GENERATION
        )


def test_fill_is_bounded_and_marks_only_after_the_last_batch(
    tickets: SqlAlchemyProjectTicketStore, project: str, db_uri: str
) -> None:
    projects = SqlAlchemyProjectStore(db_uri)
    settings_store = SqlAlchemyFactorySettingsStore(db_uri)
    settings_store.update(project, actor_user_id=OWNER, changes={"mandate": "a"})
    config = projects.get(project, user_id=OWNER).config
    config["padding"] = ""
    config["padding"] = "x" * (65536 - len(encode_config(config)))
    assert len(encode_config(config)) == 65536
    projects.update(project, user_id=OWNER, config=config)
    for _ in range(FILTER_BACKFILL_BATCH + 1):
        _create(tickets, project, [])
    with tickets._session_immediate("seed_stale_batch") as session:
        session.execute(update(SqlProjectTicket).values(owner_id="stale"))
    assert _fill(tickets, project) is None
    assert projects.get(project, user_id=OWNER).config == config
    with tickets._session("inspect_deferred_batch") as session:
        assert set(session.scalars(select(SqlProjectTicket.owner_id))) == {"stale"}
    config["padding"] = ""
    config["padding"] = "x" * (65536 - len(encode_ticket_filter_readiness(config)))
    projects.update(project, user_id=OWNER, config=config)
    first = _fill(tickets, project)
    assert first.updated == 100 and not first.ready and first.next_cursor
    with tickets._session("inspect_incomplete_generation") as session:
        row = session.get(SqlProject, (0, project))
        assert not ticket_filters_ready(ticket_store.project_entity(row).config)
        timestamp = row.updated_at
    last = _fill(tickets, project, after=first.next_cursor)
    assert last.updated == 1 and last.ready and last.next_cursor is None
    with tickets._session("inspect_completed_generation") as session:
        row = session.get(SqlProject, (0, project))
        assert row.updated_at == timestamp
        assert (
            ticket_store.project_entity(row).config["factory"]["ticket_filters_ready"]
            == TICKET_FILTER_GENERATION
        )
        assert set(session.scalars(select(SqlProjectTicket.owner_id))) == {OWNER}
    updated = projects.update(project, user_id=OWNER, config=config)
    expected = {
        **config,
        "factory": {**config["factory"], "ticket_filters_ready": TICKET_FILTER_GENERATION},
    }
    assert updated.config == expected
    assert len(encode_config(updated.config)) == 65536
    settings_store.update(project, actor_user_id=OWNER, changes={"mandate": "b"})
    expected["factory"]["mandate"] = "b"
    assert projects.get(project, user_id=OWNER).config == expected


@pytest.mark.parametrize("marker", [None, 0, True])
def test_readiness_encoding_preserves_config_and_total_limit(marker: Any) -> None:
    import json

    config = {"factory": {"enabled": True}, "padding": ""}
    if marker is not None:
        config["factory"]["ticket_filters_ready"] = marker
    config["padding"] = "x" * (65536 - len(encode_config(config)))
    before = encode_config(config)
    completed = encode_ticket_filter_readiness(config)
    assert encode_config(config) == before
    if marker is None:
        assert completed is None
    else:
        assert len(completed) <= 65536
        assert ticket_filters_ready(json.loads(completed))


@pytest.mark.parametrize("marker", [True, False, 0, "1", None])
def test_old_markers_are_not_ready(marker: Any) -> None:
    assert not ticket_filters_ready({"factory": {"ticket_filters_ready": marker}})
    assert ticket_filters_ready({"factory": {"ticket_filters_ready": TICKET_FILTER_GENERATION}})


def test_closed_global_gate_does_no_queries(
    tickets: SqlAlchemyProjectTicketStore, project: str
) -> None:
    with recorded_statements(engines=[tickets._engine]) as statements:
        assert (
            tickets.backfill_filter_columns(
                project, enabled=lambda: False, enabled_for=lambda _: True
            )
            is None
        )
    assert not statements


def test_fill_obeys_owner_and_project_gates(
    tickets: SqlAlchemyProjectTicketStore, project: str, db_uri: str
) -> None:
    assert (
        tickets.backfill_filter_columns(project, enabled=lambda: True, enabled_for=lambda _: False)
        is None
    )
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": False}
    )
    assert _fill(tickets, project) is None


@pytest.mark.parametrize("gate", ["global", "owner"])
def test_fill_rolls_back_when_gate_closes_mid_batch(
    tickets: SqlAlchemyProjectTicketStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    gate: str,
) -> None:
    ticket = _create(tickets, project, [{"key": "kind", "value": "bug"}])
    with tickets._session_immediate("seed_stale_projection") as session:
        session.execute(update(SqlProjectTicket).values(owner_id="stale", kind="old"))
    original = ticket_store._keep_filter_columns
    opened = True

    def close_gate(session: Any, row: Any, **kwargs: Any) -> None:
        nonlocal opened
        original(session, row, **kwargs)
        session.flush()
        opened = False

    monkeypatch.setattr(ticket_store, "_keep_filter_columns", close_gate)
    assert (
        tickets.backfill_filter_columns(
            project,
            enabled=lambda: opened if gate == "global" else True,
            enabled_for=lambda _: opened if gate == "owner" else True,
        )
        is None
    )
    assert _columns(tickets, project, ticket) == ("stale", None, "old")
    with tickets._session("inspect_incomplete_generation") as session:
        row = session.get(SqlProject, (0, project))
        assert not ticket_filters_ready(ticket_store.project_entity(row).config)
    monkeypatch.setattr(ticket_store, "_keep_filter_columns", original)
    assert _fill(tickets, project).ready
    assert _columns(tickets, project, ticket) == (OWNER, None, "bug")


def test_fill_isolated_by_workspace_and_project(
    tickets: SqlAlchemyProjectTicketStore, project: str, db_uri: str
) -> None:
    other = uuid.uuid4().hex
    other_ticket = _create(tickets, other, [])
    with workspace_scope(2):
        SqlAlchemyProjectStore(db_uri).create(project, "Other workspace", OWNER)
        remote = _create(tickets, project, [])
    with tickets._session_immediate("stale_other_project") as session:
        session.execute(update(SqlProjectTicket).values(owner_id="stale"))
    _fill(tickets, project)
    assert _columns(tickets, other, other_ticket)[0] == "stale"
    with workspace_scope(2):
        assert _columns(tickets, project, remote)[0] == "stale"


def test_concurrent_label_write_survives_fill(
    tickets: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket = _create(tickets, project, [{"key": "kind", "value": "bug"}])
    entered, release, writing = threading.Event(), threading.Event(), threading.Event()
    original = ticket_store._keep_filter_columns

    def hold(session: Any, row: Any, **kwargs: Any) -> None:
        if threading.current_thread().name.startswith("fill"):
            entered.set()
            assert release.wait(5)
        original(session, row, **kwargs)

    monkeypatch.setattr(ticket_store, "_keep_filter_columns", hold)

    def fill() -> Any:
        with workspace_scope(0):
            return _fill(tickets, project)

    def write() -> None:
        with workspace_scope(0):
            writing.set()
            tickets.update_ticket(
                project, ticket, actor=ACTOR, labels=[{"key": "kind", "value": "fix"}]
            )

    with (
        ThreadPoolExecutor(thread_name_prefix="fill", max_workers=1) as filler,
        ThreadPoolExecutor(max_workers=1) as writer,
    ):
        filled = filler.submit(fill)
        try:
            assert entered.wait(5)
            written = writer.submit(write)
            assert writing.wait(5)
            with pytest.raises(TimeoutError):
                written.result(timeout=0.1)
        finally:
            release.set()
        assert filled.result(timeout=5).ready
        written.result(timeout=5)
    assert _columns(tickets, project, ticket)[2] == "fix"


@pytest.mark.asyncio
async def test_worker_deduplicates_and_propagates_workspace(
    tickets: SqlAlchemyProjectTicketStore,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from omnigent.factory.ticket_filter_backfill import TicketFilterBackfill

    seen: list[int] = []
    original = tickets.backfill_filter_columns

    def record(*args: Any, **kwargs: Any) -> Any:
        seen.append(ticket_store.current_workspace_id())
        return original(*args, **kwargs)

    monkeypatch.setattr(tickets, "backfill_filter_columns", record)
    runtime = SimpleNamespace(
        tickets=tickets, enabled_for=lambda _: True, may_be_enabled=lambda: True
    )
    worker = TicketFilterBackfill(runtime)
    with workspace_scope(2):
        other = SqlAlchemyProjectStore(db_uri).create(project, "Workspace two", OWNER)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=OWNER, changes={"enabled": True}
        )
        assert other is not None
        # Use a fresh project snapshot, like the successful route gate does.
        with tickets._session("read_project") as session:
            snapshot = ticket_store.project_entity(session.get(SqlProject, (2, project)))
        worker.enqueue(snapshot)
        worker.enqueue(snapshot)
    assert len(worker._keys) == 1
    assert worker._task is not None
    await asyncio.wait_for(worker._task, timeout=5)
    await worker.stop()
    assert seen == [2]
    assert not worker._keys


@pytest.mark.asyncio
async def test_worker_defers_full_config_until_a_fresh_snapshot_has_room(
    tickets: SqlAlchemyProjectTicketStore, project: str, db_uri: str
) -> None:
    import asyncio
    from types import SimpleNamespace

    from omnigent.factory.ticket_filter_backfill import TicketFilterBackfill

    projects = SqlAlchemyProjectStore(db_uri)
    stale_snapshot = projects.get(project, user_id=OWNER)
    config = {**stale_snapshot.config, "padding": ""}
    config["padding"] = "x" * (65536 - len(encode_config(config)))
    full_snapshot = projects.update(project, user_id=OWNER, config=config)
    ticket = _create(tickets, project, [])
    with tickets._session_immediate("seed_stale_projection") as session:
        session.execute(update(SqlProjectTicket).values(owner_id="stale"))
    worker = TicketFilterBackfill(
        SimpleNamespace(tickets=tickets, enabled_for=lambda _: True, may_be_enabled=lambda: True)
    )
    worker.enqueue(stale_snapshot)
    assert worker._task is not None
    await asyncio.wait_for(worker._task, timeout=5)
    assert not worker._retry_after
    assert _columns(tickets, project, ticket)[0] == "stale"
    assert projects.get(project, user_id=OWNER).config == config
    with recorded_statements(engines=[tickets._engine]) as statements:
        for _ in range(3):
            worker.enqueue(full_snapshot)
        assert worker._task.done() and not worker._keys
    assert not statements
    smaller = projects.update(project, user_id=OWNER, config={"padding": ""})
    worker.enqueue(smaller)
    await asyncio.wait_for(worker._task, timeout=5)
    await worker.stop()
    assert ticket_filters_ready(projects.get(project, user_id=OWNER).config)
    assert _columns(tickets, project, ticket)[0] == OWNER


@pytest.mark.asyncio
async def test_worker_retries_failed_pass_from_the_beginning() -> None:
    import asyncio
    from types import SimpleNamespace

    from omnigent.factory.ticket_filter_backfill import FAILURE_RETRY_SECONDS, TicketFilterBackfill

    cursor = "a" * 32
    cursors: list[str | None] = []

    def fail_after_progress(*args: Any, **kwargs: Any) -> Any:
        cursors.append(kwargs["after"])
        if len(cursors) == 1:
            return ticket_store.FilterBackfillProgress(100, cursor, False)
        if len(cursors) == 2:
            raise RuntimeError("transient failure")
        return ticket_store.FilterBackfillProgress(0, None, True)

    runtime = SimpleNamespace(
        tickets=SimpleNamespace(backfill_filter_columns=fail_after_progress),
        enabled_for=lambda _: True,
        may_be_enabled=lambda: True,
    )
    now = [0.0]
    worker = TicketFilterBackfill(runtime, monotonic=lambda: now[0])
    snapshot = Project(
        id="b" * 32,
        name="Board",
        user_id=OWNER,
        created_at=0,
        config={"factory": {"enabled": True}},
    )
    worker.enqueue(snapshot)
    assert worker._task is not None
    await asyncio.wait_for(worker._task, timeout=5)
    worker.enqueue(snapshot)
    assert worker._task.done() and cursors == [None, cursor]
    now[0] += FAILURE_RETRY_SECONDS
    worker.enqueue(snapshot)
    await asyncio.wait_for(worker._task, timeout=5)
    await worker.stop()
    assert cursors == [None, cursor, None]


def test_legacy_missing_label_value_survives_a_write_and_fill(
    tickets: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(tickets, project, [])
    with tickets._session_immediate("seed_legacy_label") as session:
        row = session.get(SqlProjectTicket, (0, project, ticket))
        row.labels = [{"key": "kind"}]
    tickets.update_ticket(project, ticket, actor=ACTOR, title="Renamed")
    assert _columns(tickets, project, ticket)[2] is None
    assert _fill(tickets, project).ready
    assert tickets.get_ticket(project, ticket).labels == [{"key": "kind"}]


@pytest.mark.asyncio
async def test_queued_fill_rechecks_gate_before_reading(
    tickets: SqlAlchemyProjectTicketStore, project: str
) -> None:
    import asyncio
    from types import SimpleNamespace

    from omnigent.factory.ticket_filter_backfill import TicketFilterBackfill

    opened = True
    runtime = SimpleNamespace(
        tickets=tickets, enabled_for=lambda _: opened, may_be_enabled=lambda: opened
    )
    worker = TicketFilterBackfill(runtime)
    with tickets._session("read_project") as session:
        snapshot = ticket_store.project_entity(session.get(SqlProject, (0, project)))
    with recorded_statements(engines=[tickets._engine]) as statements:
        worker.enqueue(snapshot)
        opened = False
        assert worker._task is not None
        await asyncio.wait_for(worker._task, timeout=5)
    await worker.stop()
    assert not statements


@pytest.mark.asyncio
async def test_shutdown_joins_the_current_batch_and_stops_before_the_next() -> None:
    import asyncio
    from types import SimpleNamespace

    from omnigent.factory.ticket_filter_backfill import TicketFilterBackfill

    entered, release = threading.Event(), threading.Event()
    batches = []

    def batch(*args: Any, **kwargs: Any) -> Any:
        batches.append(kwargs["after"])
        entered.set()
        assert release.wait(5)
        return ticket_store.FilterBackfillProgress(100, "a" * 32, False)

    runtime = SimpleNamespace(
        tickets=SimpleNamespace(backfill_filter_columns=batch),
        enabled_for=lambda _: True,
        may_be_enabled=lambda: True,
    )
    worker = TicketFilterBackfill(runtime)
    snapshot = Project(
        id="b" * 32,
        name="Board",
        user_id=OWNER,
        created_at=0,
        config={"factory": {"enabled": True}},
    )
    worker.enqueue(snapshot)
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        worker.close()
        stopped = asyncio.create_task(worker.stop())
        await asyncio.sleep(0)
        assert not stopped.done()
    finally:
        release.set()
    await asyncio.wait_for(stopped, timeout=5)
    assert batches == [None]
    assert not worker._keys


def test_legacy_boolean_marker_is_refilled(
    tickets: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(tickets, project, [])
    with tickets._session_immediate("seed_old_marker") as session:
        session.get(
            SqlProject, (0, project)
        ).config = '{"factory":{"enabled":true,"ticket_filters_ready":true}}'
        session.execute(update(SqlProjectTicket).values(owner_id="stale"))
    assert _fill(tickets, project).updated == 1
    assert _columns(tickets, project, ticket)[0] == OWNER
