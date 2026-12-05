"""Contract tests for edge cases that HTTP journey tests can't isolate."""

import contextlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from starlette.websockets import WebSocket

from omnigent.db.db_models import SqlProjectTicket, SqlProjectTicketEvent, workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import ticket_store, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.assignees import Roles
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_kinds import is_kind_id, project_kinds
from omnigent.factory.ticket_store import (
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketStoreError,
    TicketValueTooLargeError,
)
from omnigent.factory.ticket_updates import SocketTickets, socket_tickets
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.conftest import _sqlite_db_template as _sqlite_db_template
from tests.server.test_project_access_provider import ALICE

ACTOR = EventActor(user_id=ALICE)


@pytest.fixture
def store(db_uri: str, project: str) -> Any:
    with workspace_scope(0):
        SqlAlchemyProjectStore(db_uri).create(project, "Ticket contracts", ALICE)
        yield SqlAlchemyProjectTicketStore(db_uri)


@pytest.fixture
def ticket(store: Any, project: str) -> Any:
    return _create(store, project)


@pytest.fixture
def service(store: Any, db_uri: str, project: str) -> Any:
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    owner = factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
    try:
        yield factory, FactoryCaller(ALICE, owner, LEVEL_MANAGE)
    finally:
        factory.close()


@contextlib.contextmanager
def queries(store: Any) -> Any:
    captured = []

    def capture(
        _conn: Any, _cursor: Any, _sql: Any, _params: Any, context: Any, _many: Any
    ) -> None:
        if isinstance(context.invoked_statement, sa.sql.Select):
            captured.append(context.invoked_statement)

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)


def _filter_columns(store: Any, ticket: Any, *columns: str) -> tuple[Any, ...]:
    with store._session("read_test_filter_columns") as session:
        return tuple(
            session.execute(
                sa.select(*(getattr(SqlProjectTicket, name) for name in columns)).where(
                    SqlProjectTicket.workspace_id == 0,
                    SqlProjectTicket.project_id == ticket.project_id,
                    SqlProjectTicket.id == ticket.id,
                )
            ).one()
        )


def _seed_events(store: Any, ticket: Any, count: int, **columns: Any) -> None:
    with store._engine.begin() as connection:
        template = dict(
            connection.execute(
                sa.select(SqlProjectTicketEvent.__table__)
                .where(SqlProjectTicketEvent.ticket_id == ticket.id)
                .limit(1)
            )
            .mappings()
            .one()
        )
        connection.execute(
            sa.insert(SqlProjectTicketEvent.__table__),
            [
                {
                    **template,
                    "id": uuid.uuid4().hex,
                    "position": index,
                    **{
                        name: value(index) if callable(value) else value
                        for name, value in columns.items()
                    },
                }
                for index in range(1, count + 1)
            ],
        )


def test_service_permissions(db_uri: str) -> None:
    """Service permission checks remain effective when no router checks the caller."""
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    try:
        project = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(project, "Permissions", ALICE)
        owned = factory.settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
        owner = FactoryCaller(ALICE, owned, LEVEL_MANAGE)
        filed = tickets.create_ticket(factory, owner, title="Owned")
        actions = [
            (LEVEL_EDIT, tickets.create_ticket, {"title": "Refused"}),
            (LEVEL_EDIT, tickets.comment_on_ticket, {"ticket_id": filed["id"], "text": "Refused"}),
            (LEVEL_EDIT, tickets.update_ticket, {"ticket_id": filed["id"]}),
            (
                LEVEL_EDIT,
                tickets.link_session,
                {"ticket_id": filed["id"], "session_id": uuid.uuid4().hex},
            ),
            (
                LEVEL_EDIT,
                tickets.unlink_session,
                {"ticket_id": filed["id"], "session_id": uuid.uuid4().hex},
            ),
            (LEVEL_READ, tickets.get_ticket, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.list_tickets, {}),
            (LEVEL_READ, tickets.list_events, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.list_sessions, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.related_tickets, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.pull_requests, {"ticket_id": filed["id"]}),
            (LEVEL_READ, tickets.search_tickets, {"query": "Owned"}),
            (LEVEL_READ, tickets.ticket_summary, {}),
            (LEVEL_READ, tickets.ticket_lanes, {"field": "owner"}),
            (LEVEL_READ, tickets.ticket_counts, {"field": "owner", "values": [""]}),
        ]
        for user, level in (
            ("viewer@example.test", LEVEL_READ),
            (None, LEVEL_MANAGE),
            ("visitor@example.test", 0),
        ):
            reader = FactoryCaller(user, owned, level)
            for required, action, args in actions:
                if user is not None and level >= required:
                    action(factory, reader, **args)
                    continue
                with pytest.raises(OmnigentError) as error:
                    action(factory, reader, **args)
                assert error.value.code == ErrorCode.FORBIDDEN
        local = uuid.uuid4().hex
        SqlAlchemyProjectStore(db_uri).create(local, "Local work", None)
        local_project = factory.settings.update(
            local, actor_user_id=None, changes={"enabled": True}
        )
        local_owner = FactoryCaller(None, local_project, LEVEL_MANAGE)
        filed = tickets.create_ticket(factory, local_owner, title="Local ticket")
        assert tickets.get_ticket(factory, local_owner, filed["id"])["id"] == filed["id"]
        tickets.comment_on_ticket(factory, local_owner, filed["id"], text="Local comment")
        before = tickets.list_events(factory, local_owner, filed["id"])
        tickets.update_ticket(factory, local_owner, filed["id"])
        assert tickets.list_events(factory, local_owner, filed["id"]) == before
        tickets.link_session(factory, local_owner, filed["id"], uuid.uuid4().hex)
    finally:
        factory.close()


def test_final_update_prose() -> None:
    """A final update needs at least 160 characters and at least 25 words of prose."""
    assert tickets.final_update_problem("we " * 25) is not None
    assert tickets.final_update_problem("x" * 160) is not None
    assert tickets.final_update_problem("abcdef1234567 " * 25) is not None
    assert tickets.final_update_problem("https://example.test/part " * 25) is not None
    assert tickets.final_update_problem("people can read this update " * 10) is None


def test_scanner_failure_redacts(monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:
    """A broken secret scanner stores no original agent text and records its failure."""

    caplog.set_level("INFO")

    def unavailable(_text: str) -> Any:
        raise RuntimeError("private scanner details")

    monkeypatch.setattr(tickets.redaction, "redact_log_text_with_hits", unavailable)
    caller = FactoryCaller(
        ALICE, SimpleNamespace(id=uuid.uuid4().hex), LEVEL_MANAGE, uuid.uuid4().hex
    )
    found: list[Any] = []
    assert tickets._scanned(caller, "comment", "Private text", 2000, found) == "[REDACTED]"
    assert found == [{"field": "comment", "rules": [tickets.SCAN_FAILED_RULE]}]
    assert "private" not in caplog.text
    assert tickets._scanned(caller, "title", "Private text", 3, []) == "[RE"
    with pytest.raises(OmnigentError):
        tickets._scanned_labels(caller, [{"key": "assignee", "value": "role"}], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("removal", [False, True])
async def test_watch_retries_unsent_frames(
    monkeypatch: pytest.MonkeyPatch,
    removal: bool,
) -> None:
    """Ten watches survive failed sends and reads, and idle scans emit no duplicates."""
    listener = []
    runtime = SimpleNamespace(
        on_ticket_events=lambda callback: listener.append(callback) or listener.clear
    )
    watcher = SocketTickets(runtime, ALICE)
    project, other = uuid.uuid4().hex, uuid.uuid4().hex
    ids = [uuid.uuid4().hex for _ in range(10)]
    positions = dict.fromkeys(ids, 7)
    monkeypatch.setattr(watcher, "_read_positions", lambda *_args: positions)
    try:
        watcher.watch(
            {
                "tickets": [
                    {"project_id": project if index < 7 else other, "ticket_id": key}
                    for index, key in enumerate(ids)
                ]
            }
        )
        frames = watcher.frames()
        first = await anext(frames)
        await frames.aclose()
        retried = [frame async for frame in watcher.frames()]
        assert len(retried) == 10 and retried[0] == first
        assert [frame async for frame in watcher.frames()] == []
        if removal:
            positions.clear()
        else:
            positions[ids[0]] = positions[ids[7]] = 8
        failed = False

        def read(read_project: str, keys: list[str]) -> dict[str, int]:
            nonlocal failed
            if read_project == other and not failed:
                failed = True
                raise RuntimeError("Temporary read failure")
            return {key: positions[key] for key in keys if key in positions}

        monkeypatch.setattr(watcher, "_read_positions", read)
        frames = watcher.frames()
        first = await anext(frames)
        await frames.aclose()
        delivered = [frame async for frame in watcher.frames()]
        assert delivered[0] == first
        assert [frame["ticket_id"] for frame in delivered] == (ids[:7] if removal else ids[:1])
        retried = [frame async for frame in watcher.frames()]
        assert [frame["ticket_id"] for frame in retried] == (ids[7:] if removal else ids[7:8])
        assert [frame async for frame in watcher.frames()] == []
    finally:
        watcher.close()
    assert listener == []


def test_parent_locks_and_query_bounds(store: Any, project: str, ticket: Any) -> None:
    """Appends and links lock counters; ticket/activity SQL keeps its bounds and MySQL hint."""
    with queries(store) as captured:
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR)
        store.link_session(project, ticket.id, uuid.uuid4().hex)
    parents = [query for query in captured if "FROM project_tickets" in str(query)]
    assert parents and all(query._for_update_arg is not None for query in parents)
    with queries(store) as captured:
        store.list_tickets(project)
        store.list_events(project, ticket.id)
        store.cleanup_notification_batches(project, writers_fenced=True, limit=1, dry_run=True)
    assert captured and all(query._limit_clause is not None for query in captured)
    activity = next(query for query in captured if "FROM project_ticket_events" in str(query))
    assert "FORCE INDEX (ix_project_ticket_events_position)" in str(
        activity.compile(dialect=mysql.dialect())
    )


def test_concurrent_event_positions(store: Any, project: str, ticket: Any) -> None:
    """Concurrent writers keep consecutive positions and count only comment events."""
    started = threading.Barrier(2, timeout=10)

    def append(writer: int) -> list[int]:
        with workspace_scope(0):
            started.wait()
            return [
                store.append_event(
                    project,
                    ticket.id,
                    kind="comment" if writer else "execution",
                    payload={},
                    actor=ACTOR,
                ).position
                for _ in range(4)
            ]

    with _hold_concurrent_reads(store, "project_tickets"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            positions = [position for result in pool.map(append, range(2)) for position in result]
    assert sorted(positions) == list(range(1, 9))
    current = store.get_ticket(project, ticket.id)
    assert (current.comment_count, current.next_event_position) == (4, 9)


def test_bounded_scoped_cleanup(
    store: Any, project: str, ticket: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each child delete obeys its row limit and project cleanup preserves other workspaces."""
    for _ in range(4):
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR)
    with store._session_immediate("test_child_batch") as session:
        assert (
            ticket_store._delete_child_batch(
                session,
                SqlProjectTicketEvent,
                SqlProjectTicketEvent.id,
                (0, project, ticket.id),
                limit=2,
            )
            == 2
        )
    assert len(store.list_events(project, ticket.id).items) == 3
    with workspace_scope(99):
        SqlAlchemyProjectStore(db_uri).create(project, "Retained", ALICE)
        other = store.create_ticket(
            project, title="Other workspace", description="", stage_id="open", actor=ACTOR
        )
    monkeypatch.setattr(ticket_store, "DELETE_BATCH", 2)
    before_events = store.list_events(project, ticket.id)
    delete_child_batch = ticket_store._delete_child_batch

    def interrupted(*args: Any, **kwargs: Any) -> int:
        delete_child_batch(*args, **kwargs)
        raise RuntimeError("Interrupted batch")

    with monkeypatch.context() as patch:
        patch.setattr(ticket_store, "_delete_child_batch", interrupted)
        with pytest.raises(RuntimeError, match="Interrupted batch"):
            store.delete_project_ticket_batch(project)
    assert store.get_ticket(project, ticket.id) is not None
    assert store.list_events(project, ticket.id) == before_events
    progress = store.delete_project_ticket_batch(project)
    assert progress == {"deleted": 0, "removed_rows": 2, "remaining": 1}
    assert len(store.list_events(project, ticket.id).items) == 1
    assert store.delete_project_ticket_batch(project)["remaining"] == 0
    with workspace_scope(99):
        assert store.get_ticket(project, other.id) is not None


@pytest.mark.parametrize(
    "call,expected",
    [
        (
            lambda s, t: s.create_ticket(
                "bad", title="x", description="", stage_id="open", actor=ACTOR
            ),
            TicketStoreError,
        ),
        (
            lambda s, t: s.create_ticket(
                t.project_id, title="x" * 2000, description="", stage_id="open", actor=ACTOR
            ),
            TicketValueTooLargeError,
        ),
        (
            lambda s, t: s.update_ticket(t.project_id, t.id, actor=ACTOR, related_ids=["bad"]),
            TicketStoreError,
        ),
        (
            lambda s, t: s.list_events(t.project_id, t.id, after=f"{2**31}:" + "a" * 32),
            TicketStoreError,
        ),
        (lambda s, t: s.link_session(t.project_id, t.id, "bad"), TicketStoreError),
        (lambda s, t: s.filter_lanes(t.project_id, "unknown"), TicketStoreError),
        (
            lambda s, t: s.filter_counts(
                t.project_id, "owner", [""], [str(n) for n in range(21)], cap=1
            ),
            TicketStoreError,
        ),
        (
            lambda s, t: s.filter_counts(
                t.project_id, "owner", [str(n) for n in range(9)], ["open"], cap=1
            ),
            TicketStoreError,
        ),
        (lambda s, t: ticket_store.ticket_filter(owner="a\x00b"), TicketStoreError),
        (lambda s, t: ticket_store.ticket_filter(owner="x" * 257), TicketStoreError),
        (lambda s, t: ticket_store._cursor_int("bad"), TicketStoreError),
        (lambda s, t: ticket_store._split_cursor("x", 2), TicketStoreError),
        (lambda s, t: ticket_store._require_state(99), TicketStoreError),
        (
            lambda s, t: ticket_store._pack_related([uuid.uuid4().hex for _ in range(33)]),
            TicketStoreError,
        ),
        (lambda s, t: ticket_store._page_limit(0, 100), TicketStoreError),
        (lambda s, t: ticket_store._cursor_int(str(2**31 - 1), bits=32), 2**31 - 1),
        (lambda s, t: ticket_store._cursor_int("1.5"), TicketStoreError),
        (lambda s, t: ticket_store._cursor_int(str(-(2**31) - 1), bits=32), TicketStoreError),
        (lambda s, t: ticket_store.owner_filter_id("BuildBot"), "BuildBot"),
        (lambda s, t: ticket_store.owner_filter_id("none"), "none"),
        (lambda s, t: is_kind_id(""), False),
        (lambda s, t: project_kinds({"factory": {"kinds": "bug"}}), frozenset()),
        (
            lambda s, t: project_kinds(
                {"factory": {"kinds": [{"name": "bug"}, {"id": 1}, {"id": "Bug"}]}}
            ),
            frozenset(),
        ),
        (
            lambda s, t: project_kinds({"factory": {"kinds": ["incident", "private prose", 1]}}),
            frozenset({"incident"}),
        ),
    ],
)
def test_store_input_validation(store: Any, ticket: Any, call: Any, expected: Any) -> None:
    """Malformed or oversized inputs fail before writes; valid bounds and canonical IDs survive."""
    if isinstance(expected, type):
        with pytest.raises(expected) as error:
            call(store, ticket)
        if expected is TicketStoreError:
            assert not isinstance(error.value, TicketValueTooLargeError)
    else:
        assert call(store, ticket) == expected


@pytest.mark.parametrize("outbox", [False, True])
def test_mysql_range_plans(store: Any, project: str, ticket: Any, outbox: bool) -> None:
    """MySQL executes sparse activity and outbox pages without a scan or filesort."""
    if store._dialect != "mysql":
        pytest.skip("MySQL execution plans")
    _seed_events(store, ticket, 1000, notification_state=lambda index: 0 if index >= 999 else 1)
    plans = []

    def explain(conn: Any, _cursor: Any, sql: str, args: Any, *_rest: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "project_ticket_events" in sql:
            with conn.connection.cursor() as probe:
                probe.execute("EXPLAIN " + sql, args)
                plans.extend(
                    dict(zip([col[0] for col in probe.description], row, strict=True))
                    for row in probe.fetchall()
                )

    sa.event.listen(store._engine, "before_cursor_execute", explain)
    try:
        if outbox:
            first = store.pending_notifications((0,), limit=1)
            continued = store.pending_notifications((0,), after=first.next_cursor, limit=1)
        else:
            first = store.list_events(project, ticket.id, newest_first=True, limit=1)
            continued = store.list_events(
                project, ticket.id, newest_first=True, after=first.next_cursor, limit=1
            )
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", explain)
    assert first.next_cursor and [event.position for event in continued.items] == [999]
    assert len(plans) == 2
    index = (
        "ix_project_ticket_events_notification" if outbox else "ix_project_ticket_events_position"
    )
    assert all(
        plan["key"] == plan["possible_keys"] == index and plan["type"] in ("ref", "range")
        for plan in plans
    )
    assert all("filesort" not in (plan["Extra"] or "").lower() for plan in plans)


def _create(store: Any, project: str, title: str = "Contract", **fields: Any) -> Any:
    return store.create_ticket(
        project, title=title, description="", stage_id="open", actor=ACTOR, **fields
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER])
async def test_agent_sockets_cannot_watch(header: str) -> None:
    """Agent websockets cannot register browser ticket watches."""
    runtime = SimpleNamespace(may_be_enabled=lambda: True, on_ticket_events=Mock())
    socket = WebSocket(
        {
            "type": "websocket",
            "headers": [(header.lower().encode(), b"test")],
            "app": SimpleNamespace(state=SimpleNamespace(factory=runtime)),
        },
        receive=AsyncMock(),
        send=AsyncMock(),
    )
    message = {"tickets": [{"project_id": uuid.uuid4().hex, "ticket_id": uuid.uuid4().hex}]}
    assert socket_tickets(socket, ALICE, message) is None
    runtime.on_ticket_events.assert_not_called()


def test_writes_racing_a_delete(
    store: Any,
    project: str,
    ticket: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final locked pass removes child writes that arrive after the initial sweeps."""
    monkeypatch.setattr(ticket_store, "DELETE_BATCH", 2)
    sweep = store._delete_children
    swept = 0

    def then_write(model: Any, order: Any, key: Any) -> None:
        nonlocal swept
        sweep(model, order, key)
        swept += 1
        if swept == len(ticket_store._CHILDREN):
            for _ in range(3):
                assert store.append_event(
                    project, ticket.id, kind="comment", payload={}, actor=ACTOR
                )
            assert store.link_session(project, ticket.id, uuid.uuid4().hex)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_delete_children", then_write)
        assert store.delete_ticket(project, ticket.id)
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    assert store.get_ticket(project, ticket.id) is None
    assert store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR) is None
    assert store.link_session(project, ticket.id, uuid.uuid4().hex) is None

    from omnigent.factory.ticket_store import DeleteProgress

    interrupted = _create(store, project, "Interrupted")
    store.link_session(project, interrupted.id, uuid.uuid4().hex)

    def committed_then_fail(*args: Any) -> None:
        sweep(*args)
        raise RuntimeError("Interrupted after a committed sweep")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_delete_children", committed_then_fail)
        with pytest.raises(RuntimeError, match="committed sweep"):
            store.delete_project_tickets(project)
    assert store.get_ticket(project, interrupted.id) is not None
    assert store.list_events(project, interrupted.id).items == []
    assert store.delete_project_tickets(project) == DeleteProgress(1, False)
    for _ in range(3):
        _create(store, project)
    delete = store.delete_ticket

    def lose_candidate(project: str, ticket: str) -> bool:
        assert delete(project, ticket)
        return delete(project, ticket)

    with monkeypatch.context() as patch:
        patch.setattr(store, "delete_ticket", lose_candidate)
        assert store.delete_project_tickets(project, max_tickets=2) == DeleteProgress(0, True)
    assert len(store.list_tickets(project).items) == 1


def test_cleanup_sees_committed_children(store: Any, project: str, db_uri: str) -> None:
    """Cleanup sees child rows committed after the unlocked candidate read."""
    if store._engine.dialect.name == "sqlite":
        pytest.skip("SQLite serializes writers before candidate selection.")
    ticket = _create(store, project, "Concurrent children")
    writer = SqlAlchemyProjectTicketStore(db_uri)
    committed = False

    def commit_children(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        nonlocal committed
        if (
            not committed
            and "FROM project_tickets" in statement
            and "ORDER BY project_tickets.id" in statement
            and "FOR UPDATE" not in statement
        ):
            # This read has established the cleanup snapshot, but no ticket is locked yet.
            assert conn.in_transaction()
            committed = True
            assert writer.link_session(project, ticket.id, uuid.uuid4().hex) is not None
            assert (
                writer.append_event(
                    project,
                    ticket.id,
                    kind="comment",
                    payload={"text": "Concurrent"},
                    actor=ACTOR,
                )
                is not None
            )

    sa.event.listen(store._engine, "after_cursor_execute", commit_children)
    try:
        progress = store.delete_project_ticket_batch(project)
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", commit_children)
    assert committed and progress["deleted"] == 1
    assert store.get_ticket(project, ticket.id) is None
    with store._session("check_cleanup_children") as session:
        for model, _ in ticket_store._CHILDREN:
            assert (
                session.scalar(
                    sa.select(sa.func.count())
                    .select_from(model)
                    .where(*ticket_store._child_filter(model, (0, project, ticket.id)))
                )
                == 0
            )
    assert progress == {"deleted": 1, "removed_rows": 4, "remaining": 0}


def test_cleanup_locks_one_ticket(store: Any, project: str, db_uri: str) -> None:
    """Cleanup locks the project and one ticket after an unlocked, bounded candidate read."""
    tickets = sorted(
        [_create(store, project, "Large history"), _create(store, project, "Later ticket")],
        key=lambda ticket: ticket.id,
    )
    _seed_events(
        store,
        tickets[0],
        ticket_store.DELETE_BATCH + 1,
        kind=2,
        payload={},
        created_at=0,
        notification_state=0,
    )
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.delete_project_ticket_batch(project) == {
            "deleted": 0,
            "removed_rows": 200,
            "remaining": 2,
        }
    ticket_reads = [
        query
        for query in statements
        if query.lstrip().upper().startswith("SELECT") and "FROM project_tickets" in query
    ]
    candidates = ticket_reads[0]
    assert "ORDER BY project_tickets.id" in candidates and "LIMIT" in candidates
    assert "FOR UPDATE" not in candidates
    if store._engine.dialect.name != "sqlite":
        locks = [query for query in statements if "FOR UPDATE" in query]
        assert "FROM projects" in locks[0]
        ticket_locks = [
            query
            for query in locks
            if query.lstrip().upper().startswith("SELECT") and "FROM project_tickets" in query
        ]
        assert len(ticket_locks) == 1
        assert "project_tickets.id =" in ticket_locks[0]
        assert "LIMIT" not in ticket_locks[0]
    assert store.get_ticket(project, tickets[1].id) == tickets[1]


def _digest_event(store: Any, project: str, ticket: Any, **fields: Any) -> Any:
    return store.append_event(
        project,
        ticket.id,
        kind="execution",
        actor=fields.pop("actor", ACTOR),
        payload=fields.pop("payload", {}),
        notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
        **fields,
    )


def test_overlapping_digest_reservations(
    store: Any,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only one overlapping batch wins, and its encrypted snapshot survives a member's deletion."""
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    keeper = _create(store, project, "Survivor")
    deleted = _create(store, project, "Deleted member")
    events = [
        _digest_event(store, project, deleted if index == 1 else keeper) for index in range(3)
    ]
    started = threading.Barrier(2, timeout=10)

    def reserve(selected: Any) -> Any:
        with workspace_scope(0):
            started.wait()
            return store.reserve_notification_batch(
                selected, session_id="recipient", text="Frozen snapshot with the deleted member"
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = [batch for batch in pool.map(reserve, (events[:2], events[1:])) if batch]
    assert len(batches) == 1
    batch = batches[0]
    pending = store.pending_notifications([ticket_store.NOTIFICATION_BATCH_PENDING]).items
    assert len(pending) == len(batch.members) == 2
    with store._engine.connect() as connection:
        raw = connection.execute(
            sa.select(sa.type_coerce(SqlProjectTicketEvent.payload, sa.LargeBinary)).where(
                SqlProjectTicketEvent.notification_state == ticket_store.NOTIFICATION_BATCH_PENDING
            )
        )
        assert all(b"Frozen snapshot" not in bytes(row[0]) for row in raw)
    assert all(
        ticket_store.notification_batch(store.notification_event(item)) == batch
        for item in pending
    )
    assert store.delete_ticket(project, deleted.id)
    missing = next(item for item in pending if item.ticket_id == deleted.id)
    assert store.notification_event(missing) is None
    survivor = next(item for item in pending if item.ticket_id == keeper.id)
    opened = store.notification_event(survivor)
    assert ticket_store.notification_batch(opened) == batch
    private = replace(
        opened,
        payload={**opened.payload, ticket_store.HANDOFF_PAYLOAD_KEY: {"private": "delivery"}},
    )
    public = {
        key: value
        for key, value in opened.payload.items()
        if key != ticket_store.BATCH_PAYLOAD_KEY
    }
    assert ticket_store.public_event_payload(private) == public
    assert tickets.event_view(private, Roles())["payload"] == public
    assert "deleted member" in opened.payload[ticket_store.BATCH_PAYLOAD_KEY]["text"]
    assert store.settle_notification_batch(batch, ticket_store.NOTIFICATION_QUEUED)
    assert not store.settle_notification_batch(batch, ticket_store.NOTIFICATION_SKIPPED)
    assert (
        store.notification_event(survivor).notification_state == ticket_store.NOTIFICATION_QUEUED
    )
    remaining = store.pending_notifications([ticket_store.NOTIFICATION_DIGEST_PENDING]).items
    extra = _digest_event(store, project, keeper)
    last = store.reserve_notification_batch(
        [store.notification_event(remaining[0]), extra], session_id="recipient", text="Remaining"
    )
    assert last is not None
    assert store.set_notification_state(
        remaining[0],
        ticket_store.NOTIFICATION_SKIPPED,
        expected=ticket_store.NOTIFICATION_BATCH_PENDING,
    )
    assert store.settle_notification_batch(last, ticket_store.NOTIFICATION_SKIPPED)
    assert store.pending_notifications([ticket_store.NOTIFICATION_BATCH_PENDING]).items == []


def test_digest_validation_and_rollback(
    store: Any,
    project: str,
    ticket: Any,
) -> None:
    """Batch guards run before SQL, and a failed seal rolls back every member."""
    import base64
    import random

    event = _digest_event(store, project, ticket)
    other = _digest_event(store, project, ticket, actor=EventActor(user_id="other@example.test"))
    with recorded_statements(engines=[store._engine]) as statements:
        for invalid in (
            [],
            [event] * 33,
            [event, other],
            [event, replace(event, project_id=uuid.uuid4().hex)],
        ):
            with pytest.raises(TicketStoreError):
                store.reserve_notification_batch(invalid, session_id="recipient", text="")
        with pytest.raises(TicketValueTooLargeError):
            store.reserve_notification_batch([event], session_id="recipient", text="🦉" * 2049)
        with workspace_scope(99), pytest.raises(ticket_store.EnvelopeWorkspaceError):
            store.reserve_notification_batch([event], session_id="recipient", text="")
    assert statements == []
    large = _digest_event(
        store,
        project,
        ticket,
        payload={"text": base64.b64encode(random.Random(0).randbytes(16000)).decode()},
    )
    with pytest.raises(TicketValueTooLargeError):
        store.reserve_notification_batch(
            [event, large],
            session_id="recipient",
            text=base64.b64encode(random.Random(1).randbytes(6000)).decode(),
        )
    for member in (event, large):
        opened = store.notification_event(member)
        assert opened.notification_state == ticket_store.NOTIFICATION_DIGEST_PENDING
        assert ticket_store.BATCH_PAYLOAD_KEY not in opened.payload


def test_singleton_recipient_on_retry(store: Any, project: str, ticket: Any) -> None:
    """Singleton retries preserve the recipient and enforce workspace and author checks."""
    event = _digest_event(store, project, ticket)
    recipient = uuid.uuid4().hex
    first = store.reserve_notification_singleton(event, session_id=recipient)
    assert first.notification_state == ticket_store.NOTIFICATION_SINGLETON_PENDING
    retried = store.reserve_notification_singleton(event, session_id=uuid.uuid4().hex)
    assert ticket_store.notification_singleton_recipient(retried) == recipient
    with workspace_scope(99), pytest.raises(ticket_store.EnvelopeWorkspaceError):
        store.reserve_notification_singleton(event, session_id=recipient)
    forged = replace(event, actor=EventActor(user_id="other@example.test"))
    assert store.reserve_notification_singleton(forged, session_id=recipient) is None


def test_fenced_rollback_cleanup(
    store: Any,
    project: str,
) -> None:
    """Rollback cleanup requires fenced writers and settled deliveries, and honors previews."""
    selected, elsewhere = [], []
    for workspace, scope in ((0, project), (0, uuid.uuid4().hex), (99, project)):
        with workspace_scope(workspace):
            ticket = _create(store, scope)
            for number in range(3):
                event = _digest_event(store, scope, ticket, payload={"number": number})
                batch = store.reserve_notification_batch(
                    [event], session_id="recipient", text="Frozen"
                )
                assert batch is not None
                if workspace == 0 and scope == project:
                    selected.append((event, batch))
                else:
                    assert store.settle_notification_batch(batch, ticket_store.NOTIFICATION_QUEUED)
                    elsewhere.append(event)
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(TicketStoreError):
            store.cleanup_notification_batches(project)
    assert statements == []
    with pytest.raises(TicketStoreError, match="settle pending"):
        store.cleanup_notification_batches(project, writers_fenced=True)
    for event, batch in selected:
        assert (
            store.notification_event(event).payload[ticket_store.BATCH_PAYLOAD_KEY]
            == batch.metadata
        )
        assert store.settle_notification_batch(batch, ticket_store.NOTIFICATION_QUEUED)
    with pytest.raises(TicketStoreError):
        store.cleanup_notification_batches(project)
    for dry_run, expected in ((True, 3), (False, 3), (True, 0)):
        cursor = None
        scanned = manifests = 0
        while True:
            page = store.cleanup_notification_batches(
                project, writers_fenced=True, after=cursor, limit=1, dry_run=dry_run
            )
            assert page.scanned <= 1
            scanned += page.scanned
            manifests += page.manifests
            cursor = page.next_cursor
            if cursor is None:
                break
        assert scanned == 4 and manifests == expected
    for event, _ in selected:
        opened = store.notification_event(event)
        assert opened.payload == event.payload
        assert opened.notification_state == ticket_store.NOTIFICATION_QUEUED
    for event in elsewhere:
        with workspace_scope(event.workspace_id):
            assert ticket_store.BATCH_PAYLOAD_KEY in store.notification_event(event).payload


@pytest.mark.parametrize("writer", ["create", "update", "edit", "move"])
@pytest.mark.parametrize(
    "kind,custom,expected",
    [
        ("bug", None, "bug"),
        ("private prose", None, None),
        ("private prose", ["private prose"], None),
        ("Bug", None, None),
        (" bug ", None, None),
        ("a" * 65, None, None),
        ("incident", ["incident"], "incident"),
        ("b" * 64, ["b" * 64], "b" * 64),
        ("bug", ["incident"], None),
        ("none", ["none"], "none"),
        ("none", ["incident"], None),
    ],
)
def test_safe_filter_projections(
    store: Any,
    project: str,
    writer: str,
    kind: str,
    custom: Any,
    expected: Any,
) -> None:
    """Every writer preserves tags and projects only canonical owners, roles and allowed kinds."""
    from omnigent.db.db_models import SqlProject, SqlProjectTicket
    from omnigent.factory.session_ids import UUID_SESSION_IDS
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    role = "a" * 32
    labels = [{"key": "assignee", "value": "identity:" + role}, {"key": "kind", "value": kind}]
    if custom is not None:
        with store._session_immediate("configure_test_kinds") as session:
            row = session.get(SqlProject, (0, project))
            row.config = encode_config(
                {"factory": {"kinds": [{"id": value, "name": value} for value in custom]}}
            )
    ticket = None
    if writer != "create":
        ticket = _create(store, project, labels=labels, requested_by="BuildBot")
        with store._session_immediate("seed_stale_filter_columns") as session:
            row = session.get(SqlProjectTicket, (0, project, ticket.id))
            row.owner_id = row.assignee_id = None
            row.kind = None if expected is not None else "bug"
    with recorded_statements(engines=[store._engine]) as statements:
        if writer == "create":
            ticket = _create(store, project, labels=labels, requested_by="BuildBot")
        elif writer == "update":
            store.update_ticket(project, ticket.id, actor=ACTOR, title="Updated")
        elif writer == "edit":
            store.edit_ticket(
                project,
                ticket.id,
                actor=ACTOR,
                edit=lambda *_args: ticket_store.TicketChange(title="Edited"),
            )
        else:
            with store._session_immediate("move_test_ticket") as session:
                row = session.get(SqlProjectTicket, (0, project, ticket.id), with_for_update=True)
                ticket_store.move_locked_ticket(
                    session,
                    row,
                    "done",
                    latest_update="Done",
                    payload={},
                    actor=ACTOR,
                    session_ids=UUID_SESSION_IDS,
                )
    writes = [
        sql
        for sql in statements
        if sql.startswith(("INSERT INTO project_tickets ", "UPDATE project_tickets "))
    ]
    assert len(writes) == 1 and all(
        column in writes[0] for column in ("owner_id", "assignee_id", "kind")
    )
    assert _filter_columns(store, ticket, "owner_id", "assignee_id", "kind") == (
        "BuildBot",
        role,
        expected,
    )
    assert store.get_ticket(project, ticket.id).labels == labels


@pytest.mark.parametrize(
    "assignee",
    [None, "", "Role name", "person@example.test", "a" * 32, "identity:" + "Z" * 32],
)
def test_removed_filter_projections(
    store: Any,
    project: str,
    ticket: Any,
    assignee: Any,
) -> None:
    """Removing tags clears projections, and person names or emails never become plain role IDs."""
    store.update_ticket(
        project,
        ticket.id,
        actor=ACTOR,
        labels=[
            {"key": "kind", "value": "fix"},
            {"key": "assignee", "value": "identity:" + "a" * 32},
        ],
    )
    labels = [] if assignee is None else [{"key": "assignee", "value": assignee}]
    store.update_ticket(project, ticket.id, actor=ACTOR, labels=labels)
    assert _filter_columns(store, ticket, "assignee_id", "kind") == (None, None)
    assert store.get_ticket(project, ticket.id).labels == labels


def test_bounded_summary_counts(store: Any, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Summary and lane counts read at most cap plus one row in each scoped stage cell."""
    for _ in range(4):
        _create(store, project)
    with queries(store) as captured:
        assert store.stage_counts(project, ["open"], cap=1) == {"open": 2}
        assert store.filter_counts(project, "owner", [""], ["open"], cap=1) == {("", "open"): 2}
    runtime = SimpleNamespace(tickets=store)
    caller = FactoryCaller(ALICE, SimpleNamespace(id=project, config={}), LEVEL_MANAGE)
    monkeypatch.setattr(tickets, "SUMMARY_STAGE_COUNT_MAX", 1)
    monkeypatch.setattr(tickets, "FILTER_COUNT_MAX", 1)
    summary = tickets.ticket_summary(runtime, caller)
    assert summary["stages"][0]["count"] == 1 and summary["stages"][0]["more"]
    counted = tickets.ticket_counts(runtime, caller, "owner", [""])
    assert counted["lanes"][0]["stages"][0] == {"id": "open", "count": 1, "more": True}
    for query in captured:
        subqueries = [
            node
            for node in sa.sql.visitors.iterate(query)
            if isinstance(node, sa.sql.Select) and "project_tickets" in str(node)
        ]
        assert any(
            node._limit_clause is not None and node._limit_clause.value == 2 for node in subqueries
        )


def test_search_scan_budget(store: Any, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Search windows stop at SCAN_MAX, bound SQL pages and resume from the cursor."""
    clock = iter(range(1_800_000_000, 1_800_001_000))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    matches = [_create(store, project, "Needle") for _ in range(2)]
    for _ in range(2):
        _create(store, project, "Unrelated")
    runtime = SimpleNamespace(tickets=store)
    caller = FactoryCaller(ALICE, SimpleNamespace(id=project, config={}), LEVEL_MANAGE)
    monkeypatch.setattr(tickets, "SCAN_MAX", 2)

    def hit(ticket: Any) -> Any:
        return tickets._match(ticket, ["missing"])

    with queries(store) as captured:
        first, cursor = tickets._scan(runtime, caller, hit, stage_id=None, after=None, limit=10)
        rest, end = tickets._scan(runtime, caller, hit, stage_id=None, after=cursor, limit=10)
    assert first == rest == [] and cursor and end is None
    assert len(captured) == 2 and all(query._limit_clause.value == 3 for query in captured)

    empty = tickets.search_tickets(runtime, caller, "needle", limit=1)
    assert empty["data"] == [] and empty["next_cursor"]
    for expected in reversed(matches):
        page = tickets.search_tickets(
            runtime, caller, "needle", after=empty["next_cursor"], limit=1
        )
        assert [row["id"] for row in page["data"]] == [expected.id]
        empty = page
    assert empty["next_cursor"] is None


@pytest.mark.parametrize("bound", ["related", "lanes"])
def test_related_and_lane_limits(bound: str) -> None:
    """Related ticket IDs and distinct lane values are bounded before any store call."""
    with pytest.raises(OmnigentError) as error:
        if bound == "related":
            tickets._related(None, [uuid.uuid4().hex for _ in range(33)])
        else:
            caller = FactoryCaller(ALICE, SimpleNamespace(id=uuid.uuid4().hex), LEVEL_MANAGE)
            runtime = SimpleNamespace(tickets=SimpleNamespace(filter_groups=lambda: ("owner",)))
            tickets.ticket_counts(runtime, caller, "owner", [str(n) for n in range(9)])
    assert error.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    "call",
    [
        lambda: tickets._text(" ", "title", 160),
        lambda: tickets._text("x" * 161, "title", 160),
        lambda: tickets._description("x" * 3001),
        lambda: tickets._label({"key": " "}),
        lambda: tickets._label({"key": 1}),
        lambda: tickets._label({"key": "x" * 65}),
        lambda: tickets._label({"key": "area", "value": 1}),
        lambda: tickets._label({"key": "area", "value": "x" * 257}),
        lambda: tickets._labels(None, None, [{"key": "same"}, {"key": "same"}]),
        lambda: tickets._labels(None, None, [{"key": str(n)} for n in range(21)]),
        lambda: tickets.labels_after([], [{"key": str(n)} for n in range(21)], []),
        lambda: tickets._related(None, ["invalid"]),
        lambda: tickets._related("a" * 32, ["a" * 32]),
        lambda: tickets._audience(None, "other", final=False),
        lambda: tickets._audience(None, "agents", final=True),
        lambda: tickets._page(0),
        lambda: tickets._store_cursor("wrong", "fingerprint"),
        lambda: tickets._lane_after("owner", "bad"),
        lambda: tickets._lane_after("owner", tickets._lane_cursor("owner", "a") + "!!!!"),
        lambda: tickets._output_position("١"),
    ],
)
def test_service_input_validation(call: Any) -> None:
    """Service validation rejects malformed input even when no request model runs first."""
    with pytest.raises(OmnigentError) as error:
        call()
    assert error.value.code == ErrorCode.INVALID_INPUT


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("failed", [False, True])
def test_card_summary_redaction(
    early: bool, failed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Card summaries stay bounded and safe even when only their audit scan fails."""
    scan = tickets.redaction.redact_log_text_with_hits

    def scan_summary(text: str, **kwargs: Any) -> Any:
        if failed and kwargs.get("hit_prefix_chars") is not None:
            raise RuntimeError("Summary scanner unavailable")
        return scan(text, **kwargs)

    monkeypatch.setattr(tickets.redaction, "redact_log_text_with_hits", scan_summary)
    secret = "gh" + "p_" + "Example0123456789abcdef"
    original = secret + "word " * 60 if early else "word " * 60 + secret
    caller = FactoryCaller(
        ALICE, SimpleNamespace(id=uuid.uuid4().hex), LEVEL_MANAGE, uuid.uuid4().hex
    )
    posted = tickets._comment(caller, original, "human", False)
    summary = tickets._summary(posted, original)
    assert len(summary) == 300 and secret not in summary
    audits = {entry["field"]: entry["rules"] for entry in posted["redacted"]}
    assert audits == (
        {
            "comment": ["github_token"],
            "latest_update": [tickets.SCAN_FAILED_RULE if failed else "github_token"],
        }
        if early
        else {"comment": ["github_token"]}
    )


def test_exact_owner_filters(store: Any, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lists, lanes and counts refuse owner comparisons that the database cannot make exactly."""
    runtime = SimpleNamespace(tickets=store)
    caller = FactoryCaller(ALICE, SimpleNamespace(id=project, config={}), LEVEL_MANAGE)
    filed = _create(store, project, requested_by=ALICE)
    groups = store.filter_groups
    monkeypatch.setattr(store, "filter_groups", lambda: ())
    for action in (
        lambda: tickets.list_tickets(runtime, caller, owner=ALICE),
        lambda: tickets.ticket_lanes(runtime, caller, "owner"),
        lambda: tickets.ticket_counts(runtime, caller, "owner", [ALICE]),
    ):
        with pytest.raises(OmnigentError) as error:
            action()
        assert error.value.code == ErrorCode.CONFLICT
    with pytest.raises(OmnigentError) as error:
        tickets._require_exact(runtime, "unknown")
    assert error.value.code == ErrorCode.INVALID_INPUT
    assert [item["id"] for item in tickets.list_tickets(runtime, caller)["data"]] == [filed.id]
    monkeypatch.setattr(store, "filter_groups", groups)
    assert [item["id"] for item in tickets.list_tickets(runtime, caller, owner=ALICE)["data"]] == [
        filed.id
    ]
    with pytest.raises(OmnigentError) as error:
        tickets.list_tickets(runtime, caller, owner=ALICE, completed_since=0)
    assert error.value.code == ErrorCode.INVALID_INPUT


def test_completion_scan_budget(store: Any, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Completion scans use a ten-event first page and stop at their activity budget."""
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: 1)
    snapshot = {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"}
    for _ in range(3):
        ticket = store.create_ticket(
            project, title="Done", description="", stage_id="done", actor=ACTOR
        )
        store.append_event(
            project, ticket.id, kind="updated", payload={"stage": snapshot}, actor=ACTOR
        )
    runtime = SimpleNamespace(tickets=store)
    caller = FactoryCaller(ALICE, SimpleNamespace(id=project, config={}), LEVEL_MANAGE)
    monkeypatch.setattr(tickets, "COMPLETED_SINCE_EVENT_BUDGET", 1)
    cursor, found = None, []
    while True:
        with queries(store) as captured:
            page = tickets._finished_since(
                runtime, caller, 0, stage_id=None, after=cursor, limit=10
            )
        assert len(page["data"]) == 1
        assert page["data"][0]["id"] not in found
        history = [query for query in captured if "FROM project_ticket_events" in str(query)]
        assert len(history) == 1 and history[0]._limit_clause.value == 10
        found += [item["id"] for item in page["data"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(set(found)) == 3
    ticket = replace(store.get_ticket(project, found[0]), next_event_position=20)
    history = [
        SimpleNamespace(position=19 - index, created_at=3 if index == 0 else 1, payload={})
        for index in range(10)
    ]
    read = Mock(side_effect=[history, []])
    monkeypatch.setattr(store, "recent_events", read)
    assert tickets._completion(runtime, ticket, tickets._stages(caller.project), since=2) is None
    read.assert_called_once()


def test_lane_cursor_group() -> None:
    """A cursor from another group is refused with advice to restart that group's listing."""
    with pytest.raises(OmnigentError, match="different group"):
        tickets._lane_after("owner", tickets._lane_cursor("other", "a"))


def test_bounded_owner_lanes(store: Any, project: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lane pages stop at their value cap and every value/empty-lane probe reads one row."""
    for owner in (ALICE, "other@example.test", None):
        _create(store, project, requested_by=owner)
    monkeypatch.setattr(ticket_store, "FILTER_LANES_MAX", 1)
    with queries(store) as captured:
        first = store.filter_lanes(project, "owner")
        last = store.filter_lanes(project, "owner", after=first.values[-1])
    assert first.values == [ALICE] and first.has_more and not first.has_none
    assert last.values == ["other@example.test"] and last.has_none and not last.has_more
    assert captured and all(
        query._limit_clause is not None and query._limit_clause.value == 1 for query in captured
    )


def test_encrypted_involvement_limit(
    store: Any, project: str, ticket: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session involvement keeps its 500-character cap independently of encryption overhead."""
    from omnigent.db import envelope
    from tests.db.test_envelope import _OverheadCipher

    runtime = SimpleNamespace(tickets=store, require_coordination=lambda *_args: None)
    caller = FactoryCaller(ALICE, SimpleNamespace(id=project, user_id=ALICE), LEVEL_MANAGE)
    session = uuid.uuid4().hex
    monkeypatch.setitem(envelope._ciphers, "factory", _OverheadCipher())
    tickets.link_session(runtime, caller, ticket.id, session, involvement="x" * 500)
    with pytest.raises(OmnigentError) as error:
        tickets.link_session(runtime, caller, ticket.id, session, involvement="x" * 501)
    assert error.value.code == ErrorCode.INVALID_INPUT
    assert tickets.list_sessions(runtime, caller, ticket.id)["data"][0]["involvement"] == "x" * 500


def test_duplicate_pull_request_pages(
    store: Any, project: str, ticket: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate-only output pages keep a cursor, and each history read obeys its event limit."""
    url = "https://github.com/example/repo/pull/1"
    for _ in range(3):
        store.append_event(
            project,
            ticket.id,
            kind="output",
            payload={"type": "pull_request", "url": url},
            actor=ACTOR,
        )
    monkeypatch.setattr(tickets, "EVENT_PAGE_MAX", 2)
    runtime = SimpleNamespace(tickets=store)
    caller = FactoryCaller(ALICE, SimpleNamespace(id=project, user_id=ALICE), LEVEL_MANAGE)
    with queries(store) as captured:
        first = tickets.pull_requests(runtime, caller, ticket.id)
        last = tickets.pull_requests(runtime, caller, ticket.id, after=first["next_cursor"])
    history = [query for query in captured if "FROM project_ticket_events" in str(query)]
    assert len(history) == 2 and all(query._limit_clause.value == 2 for query in history)
    assert first["data"] == last["data"] == [{"url": url}]
    assert first["next_cursor"] and last["next_cursor"] is None


@pytest.mark.parametrize("method", ["list_tickets", "list_events", "ticket_sessions"])
def test_store_page_limits(store: Any, project: str, ticket: Any, method: str) -> None:
    """Ticket, activity and session reads cap oversized requests at 100 rows plus one lookahead."""
    args = (project,) if method == "list_tickets" else (project, ticket.id)
    with queries(store) as captured:
        getattr(store, method)(*args, limit=1000)
    assert captured and all(
        query._limit_clause is not None and query._limit_clause.value == 101 for query in captured
    )


@pytest.mark.parametrize(
    "changes,problem",
    [
        ({}, "give stage_id or choose_stage"),
        (
            {"stage_id": "open", "choose_stage": lambda _project: ("open", {})},
            "give stage_id or choose_stage",
        ),
    ],
)
def test_store_creation_guards(
    store: Any, project: str, changes: dict[str, Any], problem: str
) -> None:
    """Creation requires exactly one source for its initial stage."""
    arguments = {"title": "Refused", "description": "", "actor": ACTOR, **changes}
    with pytest.raises(TicketStoreError, match=problem):
        store.create_ticket(project, **arguments)
    assert store.list_tickets(project).items == []


def test_store_keys_and_owner_comparisons(
    store: Any, project: str, ticket: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counter and view reads keep their keys; owner lanes require exact comparisons."""
    with recorded_statements(engines=[store._engine]) as rejected, pytest.raises(ValueError):
        store.newest_positions(project, [ticket.id] * (ticket_store.EVENT_PAGE_MAX + 1))
    assert rejected == []
    with queries(store) as captured:
        assert store.newest_positions(project, [ticket.id]) == {ticket.id: 0}
    sql = str(captured[0])
    assert "next_event_position" in sql and "project_ticket_events" not in sql
    assert "project_tickets.title" not in sql and "project_tickets.description" not in sql
    with pytest.raises(ValueError):
        store.newest_positions(project, [ticket.id] * 101)
    with workspace_scope(99):
        assert store.newest_positions(project, [ticket.id]) == {}
        assert store.list_tickets(project).items == []
    other = _create(store, project, "Another ticket")
    assert store.newest_positions(project, [ticket.id]) == {ticket.id: 0}
    assert store.newest_positions(uuid.uuid4().hex, [ticket.id]) == {}
    for expected in (ticket, other):
        assert store.get_ticket_with_context(project, expected.id)[0] == expected
    other = store.update_ticket(project, other.id, actor=ACTOR, stage_id="done")
    outside = _create(store, uuid.uuid4().hex, "Other project", requested_by=ALICE)
    assert [row.id for row in store.list_tickets(project, stage_id="open").items] == [ticket.id]
    assert not store.filter_lanes(outside.project_id, "owner").has_none
    assert store.stage_counts(project, ["open", "done"], cap=10) == {"open": 1, "done": 1}
    page, _names = store.list_tickets_with_roles(project, limit=1)
    assert len(page.items) == 1 and page.next_cursor
    session = uuid.uuid4().hex
    store.link_session(project, ticket.id, session)
    readers = [
        lambda scope: store.get_ticket(scope, ticket.id),
        lambda scope: store.get_ticket_with_context(scope, ticket.id)[0],
        lambda scope: store.list_tickets(scope).items,
        lambda scope: store.list_tickets_with_roles(scope)[0].items,
        lambda scope: store.list_events(scope, ticket.id).items,
        lambda scope: store.list_events_of_kind(scope, ticket.id, "created").items,
        lambda scope: store.latest_event(scope, ticket.id, "created"),
        lambda scope: store.recent_events(scope, ticket.id, "created", before=10),
        lambda scope: store.ticket_sessions(scope, ticket.id).items,
    ]
    for workspace, scope in ((99, project), (0, uuid.uuid4().hex)):
        with workspace_scope(workspace):
            assert all(not read(scope) for read in readers)
    assert store.get_ticket(project, ticket.id) == ticket
    assert {
        row.id for row in store.list_tickets(project, after=f"{2**63 - 1}:{ticket.id}").items
    } == {ticket.id, other.id}
    monkeypatch.setattr(store, "owner_comparisons_exact", lambda: False)
    assert store.filter_groups() == ()


@pytest.mark.parametrize(
    "method", ["create_ticket", "update_ticket", "edit_ticket", "append_event"]
)
def test_actor_ids_are_validated_before_writes(
    store: Any, project: str, ticket: Any, method: str
) -> None:
    """Every writer refuses malformed actor IDs without changing the ticket or its history."""
    arguments = {
        "create_ticket": {"title": "Refused", "description": "", "stage_id": "open"},
        "update_ticket": {"title": "Refused"},
        "edit_ticket": {"edit": lambda *_: ticket_store.TicketChange(title="Refused")},
        "append_event": {"kind": "comment", "payload": {}},
    }[method]
    ids = (project,) if method == "create_ticket" else (project, ticket.id)
    for field in ("agent", "session"):
        for malformed in ("bad", "", "ab" * 15 + "  "):
            actor = EventActor(**{f"{field}_id": malformed})
            with pytest.raises(TicketStoreError, match=f"{field} is not an id") as error:
                getattr(store, method)(*ids, actor=actor, **arguments)
            assert not isinstance(error.value, TicketValueTooLargeError)
            assert store.get_ticket(project, ticket.id) == ticket
            assert len(store.list_events(project, ticket.id).items) == 1


def _collected_pages(fetch: Any, key: Any, limit: int) -> list[Any]:
    rows, seen, cursor = [], set(), None
    for _ in range(10):
        page = fetch(cursor)
        keys = [key(row) for row in page.items]
        assert len(keys) <= limit and not seen.intersection(keys)
        rows.extend(page.items)
        seen.update(keys)
        cursor = page.next_cursor
        if cursor is None:
            return rows
    pytest.fail("The listing did not finish within its bounded pages.")


def test_event_and_session_pages(
    store: Any, project: str, ticket: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Event and session pages keep their ticket, cursor, row cap and candidate boundaries."""
    other = _create(store, project, "Another ticket")
    for _ in range(4):
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR)
    assert [row.position for row in store.list_events(project, ticket.id).items] == [0, 1, 2, 3, 4]
    with queries(store) as captured:
        for selected in (ticket, other):
            assert store.latest_event(project, selected.id, "created").ticket_id == selected.id
    assert len(captured) == 2 and all(
        query._limit_clause is not None and query._limit_clause.value == 1 for query in captured
    )
    events = _collected_pages(
        lambda after: store.list_events_of_kind(
            project, ticket.id, "comment", after=after, limit=2
        ),
        lambda row: row.id,
        2,
    )
    assert [row.position for row in events] == [4, 3, 2, 1]
    for reverse in (False, True):
        with queries(store) as captured:
            resumed = _collected_pages(
                lambda after, reverse=reverse: store.list_events(
                    project,
                    ticket.id,
                    after=after,
                    since_position=1,
                    limit=1,
                    newest_first=reverse,
                ),
                lambda row: row.id,
                1,
            )
        assert [row.position for row in resumed] == ([4, 3, 2] if reverse else [2, 3, 4])
        assert captured and all(
            query._limit_clause is not None and query._limit_clause.value == 2
            for query in captured
        )
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(TicketStoreError):
            store.append_event(project, ticket.id, kind="unknown", payload={}, actor=ACTOR)
    assert not statements
    sessions = sorted(uuid.uuid4().hex for _ in range(5))
    for index, session in enumerate(sessions):
        monkeypatch.setattr(ticket_store, "now_epoch", lambda index=index: 100 + index // 2)
        store.link_session(project, ticket.id, session)
    assert (
        store.link_session(project, ticket.id, sessions[0], involvement="Reviewed").involvement
        == "Reviewed"
    )
    assert store.link_session(project, ticket.id, sessions[0]).involvement == "Reviewed"
    store.link_session(project, other.id, "f" * 32)
    for newest in (False, True):
        linked = _collected_pages(
            lambda after, newest=newest: store.ticket_sessions(
                project, ticket.id, after=after, limit=2, newest_first=newest
            ),
            lambda row: row.session_id,
            2,
        )
        assert sorted(row.session_id for row in linked) == sessions
        assert [row.session_id for row in linked] == (
            list(reversed(sessions)) if newest else sessions
        )
    assert store.linked_ticket_sessions(project, ticket.id, [sessions[0], "f" * 32]) == {
        sessions[0]
    }
    with pytest.raises(ValueError):
        store.linked_ticket_sessions(project, ticket.id, sessions * 21)


def test_outbox_pages_and_state_guards(store: Any) -> None:
    """Outbox pages stay bounded; state changes enforce their scope and expected state."""
    pending, queued, skipped = (
        ticket_store.NOTIFICATION_PENDING,
        ticket_store.NOTIFICATION_QUEUED,
        ticket_store.NOTIFICATION_SKIPPED,
    )
    digest = ticket_store.NOTIFICATION_DIGEST_PENDING
    awaiting = ticket_store.NOTIFICATION_AWAITING_WORKER
    handoff = ticket_store.NOTIFICATION_HANDOFF_PENDING
    expected = []
    for workspace in (2, 1):
        with workspace_scope(workspace):
            project = uuid.uuid4().hex
            ticket = _create(store, project)
            expected.extend(store.list_events(project, ticket.id).items)
            for state in (queued, digest, skipped):
                event = store.append_event(
                    project,
                    ticket.id,
                    kind="comment",
                    payload={},
                    actor=ACTOR,
                    notification_state=state,
                )
                if state != skipped:
                    expected.append(event)
    expected.sort(
        key=lambda row: (row.workspace_id, row.project_id, row.ticket_id, row.position, row.id)
    )
    with queries(store) as captured:
        rows = _collected_pages(
            lambda after: store.pending_notifications(
                (pending, queued, digest), after=after, limit=3
            ),
            lambda row: row.id,
            3,
        )
    assert [row.id for row in rows] == [row.id for row in expected]
    assert captured and all(
        query._limit_clause is not None and query._limit_clause.value == 4 for query in captured
    )
    last = expected[-1]
    maximum = f"{last.workspace_id}:{last.project_id}:{last.ticket_id}:{2**31 - 1}:" + "f" * 32
    assert store.pending_notifications((pending, queued, digest), after=maximum).items == []
    first = expected[0]
    assert store.set_notification_state(first, queued, expected=pending)
    assert not store.set_notification_state(first, skipped, expected=pending)
    with workspace_scope(first.workspace_id):
        assert store.set_notification_state(first, awaiting, expected=queued)
        assert store.set_notification_state(
            first, handoff, expected=awaiting, worker_session_ids=[]
        )
        assert not store.set_notification_state(first, awaiting, expected=skipped)
        assert store.set_notification_state(first, awaiting, expected=handoff)
        assert store.notification_event(first).notification_state == queued
        with recorded_statements(engines=[store._engine]) as statements:
            assert store.notification_events([]) == {}
            with pytest.raises(TicketStoreError):
                store.notification_events([rows[0]] * 101)
            with pytest.raises(ticket_store.EnvelopeWorkspaceError):
                store.notification_events([rows[0], replace(rows[0], workspace_id=3)])
        assert not statements
    with pytest.raises(TicketStoreError, match="workspace"):
        store.set_notification_state(first, awaiting)
    with recorded_statements(engines=[store._engine]) as statements:
        for action in (
            lambda: store.pending_notifications((pending, 99)),
            lambda: store.set_notification_state(first, 99),
            lambda: store.set_notification_state(first, queued, expected=-1),
            lambda: store.append_event(
                first.project_id,
                first.ticket_id,
                kind="comment",
                payload={},
                actor=ACTOR,
                notification_state=99,
            ),
        ):
            with pytest.raises(TicketStoreError, match="unknown notification state"):
                action()
    assert not statements


@pytest.mark.parametrize("operation", ["manifests", "cleanup", "delete"])
def test_bulk_reads_keep_their_project_scope(store: Any, project: str, operation: str) -> None:
    """Bulk cleanup reads retain both scope predicates, and bounded deletion keeps its budget."""
    for _ in range(3):
        _create(store, project)
    outside = _create(store, uuid.uuid4().hex)
    with queries(store) as captured:
        if operation == "manifests":
            store.cleanup_notification_batches(project, writers_fenced=True, dry_run=True, limit=1)
        elif operation == "cleanup":
            store.delete_project_ticket_batch(project)
        else:
            progress = store.delete_project_tickets(project, max_tickets=1)
            assert progress.deleted == 1 and progress.has_more
    assert store.get_ticket(outside.project_id, outside.id) == outside
    names = {"project_tickets", "project_ticket_events", "project_ticket_sessions"}
    scoped = []
    for query in captured:
        for select in sa.sql.visitors.iterate(query):
            if isinstance(select, sa.sql.Select) and any(
                getattr(table, "name", None) in names for table in select.get_final_froms()
            ):
                scoped.append(" AND ".join(map(str, select._where_criteria)))
    assert scoped and all("workspace_id" in where and "project_id" in where for where in scoped)


def test_owner_cells_counts_and_stage_locks(store: Any, project: str) -> None:
    """Counts keep their cap and owner-stage cells; stage locks select only the requested stage."""
    rows = [_create(store, project) for _ in range(3)]
    _create(store, project, requested_by=ALICE)
    store.update_ticket(project, rows[0].id, actor=ACTOR, stage_id="done")
    assert store.count_project_tickets(project, limit=1) == 1
    assert store.count_project_tickets(project, limit=2) == 2
    assert store.count_project_tickets(project) == 4
    for invalid in (0, 5001):
        with pytest.raises(ValueError):
            store.count_project_tickets(project, limit=invalid)
    with workspace_scope(7):
        _create(store, project)
        assert store.count_project_tickets(project) == 1
    assert store.filter_counts(project, "owner", ["", ALICE], ["open", "done"], cap=10) == {
        ("", "open"): 2,
        ("", "done"): 1,
        (ALICE, "open"): 1,
        (ALICE, "done"): 0,
    }
    orphan = _create(store, uuid.uuid4().hex, labels=[{"key": "kind", "value": "bug"}])
    assert orphan.labels == [{"key": "kind", "value": "bug"}]
    with store._session_immediate("check_stage_lock") as session:
        assert ticket_store._lock_project(session, project)
        locked = ticket_store.lock_stage_tickets(session, project, "done", limit=2)
        assert [row.id for row in locked] == [rows[0].id]


def test_handoff_reads_bound_each_state(
    store: Any, project: str, ticket: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handoff pages stay bounded, and replies settle their session's entries atomically."""
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    worker, other = uuid.uuid4().hex, uuid.uuid4().hex
    states = (ticket_store.NOTIFICATION_AWAITING_WORKER, ticket_store.NOTIFICATION_HANDOFF_PENDING)
    expected = {}
    for state in states:
        for index in range(3):
            recipient = other if index == 1 else worker
            event = store.append_event(
                project,
                ticket.id,
                kind="comment",
                payload={ticket_store.HANDOFF_PAYLOAD_KEY: {"pending": [recipient]}},
                actor=ACTOR,
                notification_state=state,
            )
            expected[event.id] = (
                ticket_store.NOTIFICATION_QUEUED if index == 2 and state == states[0] else state,
                [] if index == 2 else [recipient],
            )
    monkeypatch.setattr(ticket_store, "EVENT_PAGE_MAX", 2)
    with store._session_immediate("check_handoff_pages") as session, queries(store) as captured:
        rows = ticket_store._awaiting_events(session, (0, project, ticket.id), lock=True)
        assert [sum(row.notification_state == state for row in rows) for state in states] == [2, 2]
    assert len(captured) == 2 and all(
        query._limit_clause is not None and query._limit_clause.value == 2 for query in captured
    )

    def history() -> list[Any]:
        return _collected_pages(
            lambda cursor: store.list_events(project, ticket.id, after=cursor, limit=2),
            lambda row: row.id,
            2,
        )

    def reply(by: str = worker) -> None:
        with monkeypatch.context() as sealing:
            sealing.setattr(
                cipher, "encrypt", Mock(side_effect=AssertionError("Scalar encryption"))
            )
            store.edit_ticket(
                project,
                ticket.id,
                actor=ACTOR,
                edit=lambda *_: ticket_store.TicketChange(
                    comment={"text": "Answered"}, settles_handoffs_for=by
                ),
            )

    before = store.get_ticket(project, ticket.id), history()
    select_rows = ticket_store.select_envelope_rows

    def broken(session: Any, statement: Any, model: Any) -> Any:
        with monkeypatch.context() as patch:
            if model is SqlProjectTicketEvent:
                patch.setattr(cipher, "failure", "decrypt")
            return select_rows(session, statement, model)

    with monkeypatch.context() as patch:
        patch.setattr(ticket_store, "select_envelope_rows", broken)
        with pytest.raises(envelope.EnvelopeCipherUnavailableError):
            reply()
    assert (store.get_ticket(project, ticket.id), history()) == before
    reply()
    assert {
        row.id: (row.notification_state, row.payload[ticket_store.HANDOFF_PAYLOAD_KEY]["pending"])
        for row in history()
        if ticket_store.HANDOFF_PAYLOAD_KEY in row.payload
    } == expected

    pending_rows = [row for row in history() if row.id in expected]
    for row in pending_rows:
        if row.notification_state == ticket_store.NOTIFICATION_HANDOFF_PENDING:
            assert store.set_notification_state(
                row,
                ticket_store.NOTIFICATION_AWAITING_WORKER,
                expected=ticket_store.NOTIFICATION_HANDOFF_PENDING,
            )
    for recipient in (other, worker, other, worker):
        reply(recipient)
    assert {
        row.id: (row.notification_state, row.payload[ticket_store.HANDOFF_PAYLOAD_KEY]["pending"])
        for row in history()
        if row.id in expected
    } == {key: (ticket_store.NOTIFICATION_QUEUED, []) for key in expected}


@pytest.mark.asyncio
async def test_watch_input_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Watch input is sanitized, deduplicated and capped before it reaches the database."""
    runtime = SimpleNamespace(on_ticket_events=lambda _callback: lambda: None)
    watcher = SocketTickets(runtime, ALICE)
    reads = []

    def read(project: str, keys: list[str]) -> dict[str, int]:
        reads.append((project, list(keys)))
        return dict.fromkeys(keys, 0)

    monkeypatch.setattr(watcher, "_read_positions", read)
    projects = [uuid.uuid4().hex, uuid.uuid4().hex]
    keys = [uuid.uuid4().hex for _ in range(12)]
    inputs = [
        {"project_id": projects[int(index >= 7)], "ticket_id": key}
        for index, key in enumerate(keys)
    ]
    try:
        assert not watcher.watch({})
        watcher.watch(
            {"tickets": [None, {}, {"project_id": [], "ticket_id": 3}] + inputs[:1] * 3 + inputs}
        )
        frames = [frame async for frame in watcher.frames()]
        assert [frame["ticket_id"] for frame in frames] == keys[:10]
        assert reads == [(projects[0], keys[:7]), (projects[1], keys[7:10])]
        watcher.watch({"tickets": []})
        assert [frame async for frame in watcher.frames()] == []
        assert len(reads) == 2
    finally:
        watcher.close()


@pytest.mark.parametrize(
    "url", ["https://git.example.com/team/repo", "https://me:pw@github.com/a/b/pull/1"]
)
def test_pull_request_link_path(url: str) -> None:
    """A pull-request link needs a matching path and cannot contain credentials."""
    from omnigent.factory.ticket_outputs import pull_request_url

    with pytest.raises(OmnigentError) as error:
        pull_request_url(url)
    assert error.value.code == ErrorCode.INVALID_INPUT


def test_ticket_cipher_failure_is_atomic(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Failed sealing changes neither an existing ticket nor a newly created one."""
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    ticket = _create(store, project)
    assert cipher.calls == [("encrypt", 0, 5)]
    cipher.calls.clear()
    assert store.list_tickets(project).items == [ticket]
    assert cipher.calls == [("decrypt", 0, 4)]
    cipher.calls.clear()
    ticket = store.update_ticket(
        project, ticket.id, actor=ACTOR, title="Renamed", description="New text"
    )
    assert cipher.calls == [("decrypt", 0, 4), ("encrypt", 0, 3)]
    assert (ticket.title, ticket.description) == ("Renamed", "New text")
    other = _create(store, project, "Another")
    cipher.calls.clear()
    assert len(store.list_tickets(project, limit=1).items) == 1
    assert cipher.calls == [("decrypt", 0, 8)]
    assert store.delete_ticket(project, other.id)
    events = store.list_events(project, ticket.id)
    for write in (
        lambda: store.update_ticket(project, ticket.id, actor=ACTOR, title="Not saved"),
        lambda: _create(store, project, "Not created"),
    ):
        cipher.failure = "encrypt"
        with pytest.raises(envelope.EnvelopeCipherUnavailableError):
            write()
        cipher.failure = None
        assert store.get_ticket(project, ticket.id) == ticket
        assert store.list_events(project, ticket.id) == events
        assert [row.id for row in store.list_tickets(project).items] == [ticket.id]

    caplog.clear()
    cipher.damage = 0
    with pytest.raises(envelope.EnvelopeDecodeError):
        store.list_tickets(project)
    assert "Unreadable stored content in project_tickets" in caplog.text
    assert all(value not in caplog.text for value in ("Renamed", "New text", "damaged item"))


@pytest.mark.parametrize("encrypted", [False, True])
def test_completion_history(
    service: Any, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    """End-stage chains retain their date across pages and removed stages."""
    monkeypatch.setattr(tickets, "COMPLETION_FIRST_PAGE", 2)
    monkeypatch.setattr(tickets, "COMPLETION_PAGE", 2)
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    if encrypted:
        monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    factory, owner = service
    clock = iter(range(1_800_000_000, 1_800_100_000, 7))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    stages = [
        {"id": "open", "name": "Open"},
        {"id": "review", "name": "Review"},
        {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
        {"id": "cancelled", "name": "Cancelled", "is_complete": True, "outcome": "cancelled"},
    ]
    factory.settings.update_stages(
        owner.project.id, actor=ACTOR, document={"stages": stages}, moves={}
    )
    owner = replace(owner, project=factory.project(owner.project.id))
    ticket = tickets.create_ticket(factory, owner, title="Completion history")["id"]
    first = tickets.update_ticket(factory, owner, ticket, stage_id="done")["completed_at"]
    assert first is not None
    for stage in ("cancelled", "done"):
        assert (
            tickets.update_ticket(factory, owner, ticket, stage_id=stage)["completed_at"] == first
        )
    assert tickets.update_ticket(factory, owner, ticket, stage_id="open")["completed_at"] is None
    second = tickets.update_ticket(factory, owner, ticket, stage_id="done")["completed_at"]
    assert second > first
    assert (
        tickets.create_ticket(factory, owner, title="Filed done", stage_id="done")["completed_at"]
        is None
    )
    later = tickets.create_ticket(factory, owner, title="Later completion")["id"]
    later_finish = tickets.update_ticket(factory, owner, later, stage_id="done")["completed_at"]
    tickets.create_ticket(factory, owner, title="Still active")
    assert [
        item["id"] for item in tickets.list_tickets(factory, owner, completed_since=second)["data"]
    ] == [later, ticket]
    tickets.update_ticket(factory, owner, ticket, stage_id="open")
    tickets.update_ticket(factory, owner, ticket, stage_id="review")
    moved = factory.tickets.latest_event(owner.project.id, ticket, "updated").created_at
    stages[1] = {**stages[1], "is_complete": True, "outcome": "done"}
    factory.settings.update_stages(
        owner.project.id, actor=ACTOR, document={"stages": stages}, moves={}
    )
    owner = replace(owner, project=factory.project(owner.project.id))
    assert tickets.get_ticket(factory, owner, ticket)["completed_at"] == moved
    factory.settings.update_stages(
        owner.project.id,
        actor=ACTOR,
        document={"stages": [stage for stage in stages if stage["id"] != "done"]},
        moves={"done": "cancelled"},
    )
    owner = replace(owner, project=factory.project(owner.project.id))
    assert tickets.get_ticket(factory, owner, later)["completed_at"] == later_finish


@pytest.mark.parametrize("source", ["refresh", "comment", "created_label", "updated_label"])
def test_redacted_ask_boundaries(
    service: Any, db_uri: str, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated redacted asks refresh routing, and truncation keeps the intended recipient."""
    factory, owner = service
    session = uuid.uuid4().hex
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=session, project_id=owner.project.id
    )
    agent = replace(owner, source_session_id=session)
    peer = "peer@example.test"
    monkeypatch.setattr(
        factory,
        "project_members",
        lambda *_args, **_kwargs: {ALICE: LEVEL_MANAGE, peer: LEVEL_EDIT},
    )
    if source == "refresh":
        secret = "gh" + "p_" + "Example0123456789abcdef"
        filed = tickets.create_ticket(
            factory,
            agent,
            title="Repeated ask",
            labels=[{"key": "needs-human", "value": secret + "?"}],
        )
        for suffix in ("", "B", "B"):
            previous = filed["ask"]["position"]
            filed = tickets.update_ticket(
                factory,
                agent,
                filed["id"],
                add_labels=[{"key": "needs-human", "value": secret + suffix + "?"}],
                comment="@peer please review.",
            )
            assert filed["ask"]["responders"] == [peer]
            assert filed["ask"]["position"] > previous
        previous = filed["ask"]["position"]
        filed = tickets.update_ticket(
            factory,
            agent,
            filed["id"],
            add_labels=[{"key": "needs-human", "value": "sk-" + "TestKey123" * 2 + "?"}],
        )
        assert filed["ask"]["position"] > previous
        latest = tickets.list_events(factory, owner, filed["id"])["data"][-1]
        assert latest["kind"] == "ask"
        assert latest["payload"]["redacted"] == [{"field": "label:0", "rules": ["sk_api_key"]}]
        followup = tickets.comment_on_ticket(
            factory, agent, filed["id"], text="Still checking " + secret
        )
        assert followup["comment"]["payload"]["audience"] == "human"
        assert {entry["field"] for entry in followup["comment"]["payload"]["redacted"]} == {
            "comment",
            "latest_update",
        }
    else:
        text = "Notes. " + "x " * (236 if source == "comment" else 116) + "token=x @peer"
        labels = [{"key": "needs-human", "value": "Question" if source == "comment" else text}]
        if source == "created_label":
            filed = tickets.create_ticket(factory, agent, title="Question", labels=labels)
        else:
            ticket = tickets.create_ticket(factory, owner, title="Question")["id"]
            filed = tickets.update_ticket(
                factory,
                agent,
                ticket,
                add_labels=labels,
                comment=text if source == "comment" else None,
            )
        assert filed["ask"]["responders"] == [peer]
        assert "token=[REDACTED]" in filed["ask"]["question"]
    assert "token=x" not in repr(factory.tickets.get_ticket(owner.project.id, filed["id"]))


def test_legacy_label_projection(store: Any, project: str, ticket: Any) -> None:
    """A title-only write preserves a legacy label whose value is absent."""
    with store._session_immediate("seed_legacy_test_label") as session:
        row = session.get(SqlProjectTicket, (0, project, ticket.id))
        row.labels = [{"key": "kind"}]
    updated = store.update_ticket(project, ticket.id, actor=ACTOR, title="Renamed")
    assert updated.labels == [{"key": "kind"}]
    assert _filter_columns(store, updated, "kind") == (None,)


def test_creation_retries_the_whole_transaction(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A serialization retry creates one ticket and exactly one initial event."""
    from omnigent.db import utils

    class SerializationFailure(Exception):
        sqlstate = "40001"

    commits = 0
    commit = sa.orm.Session.commit

    def interrupted(session: Any) -> None:
        nonlocal commits
        commits += 1
        if commits == 1:
            raise sa.exc.DBAPIError("COMMIT", {}, SerializationFailure(), False)
        commit(session)

    with monkeypatch.context() as patch:
        patch.setattr(utils, "is_cockroachdb", lambda _dialect: True)
        patch.setattr(sa.orm.Session, "commit", interrupted)
        ticket = _create(store, project)
    assert commits == 2 and store.list_tickets(project).items == [ticket]
    assert [(row.kind, row.position) for row in store.list_events(project, ticket.id).items] == [
        ("created", 0)
    ]


def test_edits_use_locked_state(store: Any, project: str, ticket: Any) -> None:
    """No-op edits write nothing; project-dependent edits need the locked project."""
    with recorded_statements(engines=[store._engine]) as statements:
        unchanged = store.edit_ticket(
            project,
            ticket.id,
            actor=ACTOR,
            edit=lambda *_: ticket_store.TicketChange(title=ticket.title),
        )
    assert unchanged == (ticket, [])
    assert not any(sql.startswith("UPDATE project_tickets") for sql in statements)
    orphan = _create(store, uuid.uuid4().hex)
    assert (
        store.edit_ticket(
            orphan.project_id,
            orphan.id,
            actor=ACTOR,
            lock_project=True,
            edit=lambda *_: ticket_store.TicketChange(title="Not saved"),
        )
        is None
    )
    chosen = store.create_ticket(
        project,
        title="Chosen",
        description="",
        actor=ACTOR,
        choose_stage=lambda locked: ("review", {"chosen": locked.id}),
        payload={"source": "board"},
    )
    assert chosen.stage_id == "review"
    assert store.list_events(project, chosen.id).items[0].payload == {
        "source": "board",
        "chosen": project,
    }


def test_oversized_event_is_not_appended(store: Any, project: str, ticket: Any) -> None:
    """An oversized event is refused without advancing the ticket or its history."""
    import random

    with pytest.raises(TicketValueTooLargeError):
        store.append_event(
            project,
            ticket.id,
            kind="comment",
            actor=ACTOR,
            payload={"text": random.Random(0).randbytes(20_000).hex()},
        )
    assert store.get_ticket(project, ticket.id) == ticket
    assert len(store.list_events(project, ticket.id).items) == 1


def test_binding_errors_keep_their_type() -> None:
    """An unrelated binding error must not be reported as a stored-size overflow."""
    error = sa.exc.StatementError("binding failed", None, None, ValueError("invalid value"))
    with pytest.raises(sa.exc.StatementError) as caught:
        ticket_store._sized(Mock(side_effect=error))
    assert caught.value is error


def test_outbox_deduplicates_state_scans(
    store: Any, project: str, ticket: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated states cost one scan each, and a row moving between scans appears once."""
    pending, queued = ticket_store.NOTIFICATION_PENDING, ticket_store.NOTIFICATION_QUEUED
    first = store.list_events(project, ticket.id).items[0]
    second = store.append_event(
        project, ticket.id, kind="comment", actor=ACTOR, payload={}, notification_state=queued
    )
    with queries(store) as captured:
        page = store.pending_notifications((pending, queued) * 3)
    assert len(captured) == 2 and [row.id for row in page.items] == [first.id, second.id]
    maker = store._session

    @contextlib.contextmanager
    def moving(query_name: str) -> Any:
        with maker(query_name) as session:
            execute = session.execute
            reads = 0

            def read(statement: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal reads
                reads += 1
                if reads == 2:
                    execute(
                        sa.update(SqlProjectTicketEvent)
                        .where(
                            SqlProjectTicketEvent.workspace_id == 0,
                            SqlProjectTicketEvent.project_id == project,
                            SqlProjectTicketEvent.id == first.id,
                        )
                        .values(notification_state=queued)
                    )
                return execute(statement, *args, **kwargs)

            session.execute = read
            yield session

    monkeypatch.setattr(store, "_session", moving)
    assert [row.id for row in store.pending_notifications((pending, queued)).items] == [
        first.id,
        second.id,
    ]


@pytest.mark.parametrize("payload", [None, b"invalid-envelope"])
def test_notification_damage_is_isolated(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    """A damaged payload keeps its error slot and metric while the rest open in one batch."""
    from omnigent.db import envelope, envelope_rows
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    ticket = _create(store, project)
    bad, good = [
        store.append_event(project, ticket.id, kind="comment", actor=ACTOR, payload={"text": text})
        for text in ("Bad", "Good")
    ]
    stored = (
        payload
        if isinstance(payload, bytes)
        else envelope.seal_envelopes(
            0,
            [payload],
            max_stored_bytes=ticket_store.PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
            domain="factory",
        )[0]
    )
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.id == bad.id,
            )
            .values(payload=sa.type_coerce(stored, sa.LargeBinary))
        )
    pending = store.pending_notifications([ticket_store.NOTIFICATION_PENDING]).items
    before = envelope_rows.UNREADABLE_ROWS[SqlProjectTicketEvent.__tablename__]
    cipher.calls.clear()
    opened = store.notification_events(pending)
    assert isinstance(opened[bad.id], envelope.EnvelopeDecodeError) and opened[good.id] == good
    assert envelope_rows.UNREADABLE_ROWS[SqlProjectTicketEvent.__tablename__] == before + 1
    assert cipher.calls == [("decrypt", 0, len(pending) - int(isinstance(payload, bytes)))]


def test_owner_views_preserve_filers_and_cells(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner pages bind stages and serialize each lane's own count and saturation flag."""
    factory, owner = service
    peer = replace(owner, user_id="peer@example.test", level=LEVEL_EDIT)
    clock = iter(range(1_800_000_000, 1_800_100_000, 7))
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: next(clock))
    owned = [tickets.create_ticket(factory, owner, title="Owned")["id"] for _ in range(3)]
    other = tickets.create_ticket(factory, peer, title="Peer")
    assert other["requested_by"] == peer.user_id
    unowned = [_create(factory.tickets, owner.project.id).id for _ in range(2)]
    assert {item["id"] for item in tickets.list_tickets(factory, owner, owner="")["data"]} == set(
        unowned
    )
    tickets.update_ticket(factory, owner, owned[0], stage_id="review")
    page = tickets.list_tickets(factory, owner, owner=ALICE, stage_id="open", limit=1)
    assert [item["id"] for item in page["data"]] == [owned[2]]
    assert [
        item["id"]
        for item in tickets.list_tickets(
            factory, owner, owner=ALICE, stage_id="open", after=page["next_cursor"]
        )["data"]
    ] == [owned[1]]
    with pytest.raises(OmnigentError) as error:
        tickets.list_tickets(
            factory, owner, owner=ALICE, stage_id="review", after=page["next_cursor"]
        )
    assert error.value.code == ErrorCode.INVALID_INPUT
    assert tickets.ticket_lanes(factory, owner, "owner")["lanes"] == [
        {"value": ALICE},
        {"value": peer.user_id},
        {"value": "", "no_value": True},
    ]
    monkeypatch.setattr(tickets, "FILTER_COUNT_MAX", 1)
    counts = tickets.ticket_counts(factory, owner, "owner", [ALICE, peer.user_id, ""])
    assert [lane["stages"][0] for lane in counts["lanes"]] == [
        {"id": "open", "count": 1, "more": True},
        {"id": "open", "count": 1, "more": False},
        {"id": "open", "count": 1, "more": True},
    ]


def test_stage_writes_refresh_the_locked_project(service: Any) -> None:
    """A stale caller cannot file or move a ticket into a stage that was removed."""
    factory, stale = service
    ticket = tickets.create_ticket(factory, stale, title="Keep open")["id"]
    factory.settings.update_stages(
        stale.project.id,
        actor=ACTOR,
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
            ]
        },
        moves={},
    )
    for action in (
        lambda: tickets.create_ticket(factory, stale, title="Removed", stage_id="review"),
        lambda: tickets.update_ticket(factory, stale, ticket, stage_id="review"),
    ):
        with pytest.raises(OmnigentError) as error:
            action()
        assert error.value.code == ErrorCode.INVALID_INPUT
    assert factory.tickets.count_project_tickets(stale.project.id) == 1
    assert factory.tickets.get_ticket(stale.project.id, ticket).stage_id == "open"


def test_summary_totals_keep_outcomes_separate(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delivered and cancelled totals count current stages and propagate capped cells."""
    factory, owner = service
    factory.settings.update_stages(
        owner.project.id,
        actor=ACTOR,
        document={
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
                {"id": "shipped", "name": "Shipped", "is_complete": True, "outcome": "done"},
                {
                    "id": "cancelled",
                    "name": "Cancelled",
                    "is_complete": True,
                    "outcome": "cancelled",
                },
            ]
        },
        moves={},
    )
    owner = replace(owner, project=factory.project(owner.project.id))
    for stage in ("done", "done", "shipped", "done"):
        filed = tickets.create_ticket(factory, owner, title="Completed")["id"]
        tickets.update_ticket(factory, owner, filed, stage_id=stage)
    tickets.update_ticket(factory, owner, filed, stage_id="cancelled")
    summary = tickets.ticket_summary(factory, owner)
    assert summary["delivered"] == {"count": 3, "more": False}
    assert summary["cancelled"] == {"count": 1, "more": False}
    monkeypatch.setattr(tickets, "SUMMARY_STAGE_COUNT_MAX", 1)
    summary = tickets.ticket_summary(factory, owner)
    assert summary["delivered"] == {"count": 2, "more": True}
    assert summary["cancelled"] == {"count": 1, "more": False}


def test_agent_audits_describe_only_changed_fields(
    service: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clean and unchanged agent fields have no audit; redaction expansion stays bounded."""
    factory, owner = service
    session = uuid.uuid4().hex
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=session, project_id=owner.project.id
    )
    agent = replace(owner, source_session_id=session)
    secret = "gh" + "p_" + "Example0123456789abcdef"
    filed = tickets.create_ticket(factory, agent, title="Clean", description="Clean")

    def latest() -> Any:
        return tickets.list_events(factory, owner, filed["id"])["data"][-1]["payload"]

    assert "redacted" not in latest()
    for field in ("title", "description"):
        tickets.update_ticket(factory, agent, filed["id"], **{field: "Rotate " + secret})
        assert latest()["redacted"] == [{"field": field, "rules": ["github_token"]}]
    tickets.update_ticket(
        factory,
        agent,
        filed["id"],
        title="Rotate " + secret,
        add_labels=[{"key": "area", "value": "login"}],
    )
    assert "redacted" not in latest()
    expanded = tickets.update_ticket(factory, agent, filed["id"], title="token=x " * 20)
    assert expanded["title"] == ("token=[REDACTED] " * 20)[: tickets.TITLE_MAX_CHARS]
    tickets.comment_on_ticket(factory, owner, filed["id"], text="Human summary")
    assert (
        tickets.comment_on_ticket(
            factory, agent, filed["id"], text="Private progress", audience="agents"
        )["ticket"]["latest_update"]
        == "Human summary"
    )

    before = tickets.get_ticket(factory, owner, filed["id"])
    history = tickets.list_events(factory, owner, filed["id"])
    with pytest.raises(OmnigentError) as error:
        tickets.update_ticket(
            factory,
            agent,
            filed["id"],
            title="Changed",
            add_labels=[{"key": "assignee", "value": "CaseMix1234567890" * 2 + "@example.test"}],
        )
    assert error.value.code == ErrorCode.INVALID_INPUT
    assert tickets.get_ticket(factory, owner, filed["id"]) == before
    assert tickets.list_events(factory, owner, filed["id"]) == history
    question = {"key": "needs-human", "value": "Which browser?"}
    clean = tickets.create_ticket(factory, agent, title="Clean ask", labels=[question])
    events = tickets.list_events(factory, owner, clean["id"])
    assert (
        tickets.update_ticket(factory, agent, clean["id"], add_labels=[question])["ask"]
        == clean["ask"]
    )
    assert tickets.list_events(factory, owner, clean["id"]) == events

    def broken_scan(_text: str, **_kwargs: Any) -> Any:
        raise RuntimeError("Scanner unavailable")

    monkeypatch.setattr(tickets.redaction, "redact_log_text_with_hits", broken_scan)
    with pytest.raises(OmnigentError):
        tickets.update_ticket(
            factory,
            agent,
            filed["id"],
            stage_id="done",
            comment="People can read this update about the work we completed. " * 5,
            final=True,
        )
    assert tickets.get_ticket(factory, owner, filed["id"]) == before
    assert tickets.list_events(factory, owner, filed["id"]) == history


def test_encrypted_views_share_one_batch(service: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ticket views decrypt fields, public role names and asks together, excluding instructions."""
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    factory, owner = service
    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    role = factory.identities.create_identity(
        owner.project.id,
        name="Builder",
        actor_user_id=ALICE,
        instructions="private-role-instructions",
    )
    decrypted: list[Any] = []
    decrypt = cipher.decrypt_many

    def record(workspace: Any, items: Any) -> Any:
        result = decrypt(workspace, items)
        decrypted.extend(result)
        return result

    monkeypatch.setattr(cipher, "decrypt_many", record)
    filed = tickets.create_ticket(
        factory,
        owner,
        title="Assigned",
        labels=[
            {"key": "assignee", "value": role.name},
            {"key": "needs-human", "value": "Proceed?"},
        ],
    )
    assert factory._stores["usage_delivery"].flush()
    for read in (
        lambda: tickets.get_ticket(factory, owner, filed["id"]),
        lambda: tickets.list_tickets(factory, owner),
        lambda: tickets.list_tickets(factory, owner, stage_id=filed["stage_id"], owner=ALICE),
        lambda: tickets.list_tickets(factory, owner, owner=ALICE),
    ):
        cipher.calls.clear()
        decrypted.clear()
        with monkeypatch.context() as measured:
            measured.setattr(
                cipher, "decrypt", Mock(side_effect=AssertionError("Scalar decryption"))
            )
            result = read()
        view = result["data"][0] if "data" in result else result
        assert view["labels"][0]["value"] == "Builder"
        assert [(operation, workspace) for operation, workspace, _ in cipher.calls] == [
            ("decrypt", 0)
        ]
        assert not any(
            isinstance(value, bytes) and b"private-role-instructions" in value
            for value in decrypted
        )
        if "data" not in result:
            assert view["ask"] == filed["ask"]

    unassigned = tickets.create_ticket(factory, owner, title="Unassigned")
    assert factory._stores["usage_delivery"].flush()
    expected = {filed["id"]: filed["labels"], unassigned["id"]: unassigned["labels"]}
    seen, cursor = [], None
    for _ in range(2):
        cipher.calls.clear()
        with monkeypatch.context() as measured:
            measured.setattr(
                cipher, "decrypt", Mock(side_effect=AssertionError("Scalar decryption"))
            )
            page = tickets.list_tickets(factory, owner, limit=1, after=cursor)
        [view] = page["data"]
        seen.append(view["id"])
        assert view["labels"] == expected[view["id"]]
        assert [operation for operation, _workspace, _count in cipher.calls] == ["decrypt"]
        cursor = page["next_cursor"]
        assert (cursor is None) == (len(seen) == 2)
    assert set(seen) == set(expected)


@pytest.mark.parametrize("damage", ["ask-envelope", "ask-json", "role"])
@pytest.mark.parametrize("needed", [False, True])
def test_encrypted_damage_is_read_only_when_needed(
    service: Any, monkeypatch: pytest.MonkeyPatch, damage: str, needed: bool
) -> None:
    """Real damaged envelopes and decoded values block views only while their fields are needed."""
    from omnigent.db import envelope
    from omnigent.db.db_models import (
        PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
        SqlProjectIdentity,
    )
    from tests.db.test_envelope import _BatchCipher

    factory, owner = service
    monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    role = factory.identities.create_identity(
        owner.project.id, name="Builder", actor_user_id=ALICE
    )
    labels = [{"key": "assignee", "value": role.name}] if damage == "role" and needed else []
    if damage.startswith("ask"):
        labels = [{"key": "needs-human", "value": "Proceed?"}]
    filed = tickets.create_ticket(factory, owner, title="Readable", labels=labels)
    if damage.startswith("ask") and not needed:
        tickets.update_ticket(factory, owner, filed["id"], remove_labels=["needs-human"])
    raw = (
        envelope.seal_envelopes(
            0,
            ["not an object"],
            max_stored_bytes=PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
            domain="factory",
        )[0]
        if damage == "ask-json"
        else b"invalid-envelope"
    )
    with factory.tickets._session("damage_view_field") as session:
        statement = (
            sa.update(SqlProjectIdentity)
            .where(
                SqlProjectIdentity.project_id == owner.project.id, SqlProjectIdentity.id == role.id
            )
            .values(name=sa.literal(raw, type_=sa.LargeBinary))
            if damage == "role"
            else sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.ticket_id == filed["id"],
                SqlProjectTicketEvent.kind == ticket_store.EVENT_KINDS["ask"],
            )
            .values(payload=sa.literal(raw, type_=sa.LargeBinary))
        )
        assert session.execute(statement).rowcount == 1
    reads = [lambda: tickets.get_ticket(factory, owner, filed["id"])]
    if damage == "role":
        reads.append(lambda: tickets.list_tickets(factory, owner))
    from omnigent.db.envelope_rows import UNREADABLE_ROWS

    before = UNREADABLE_ROWS[SqlProjectIdentity.__tablename__]
    for read in reads:
        if needed:
            with pytest.raises(envelope.EnvelopeDecodeError):
                read()
        else:
            result = read()
            view = result["data"][0] if "data" in result else result
            assert view["title"] == "Readable"

    if damage == "role":
        assert UNREADABLE_ROWS[SqlProjectIdentity.__tablename__] == before + (2 if needed else 0)


def test_rejected_store_edits_leave_no_changes(
    store: Any, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rejected edits roll back their fields and counters, including mixed stage moves."""
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", 5)
    monkeypatch.setattr(ticket_store, "STAGE_MOVE_RESERVE", 2)
    ticket = _create(store, project)
    for _ in range(2):
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR)
    before = store.get_ticket(project, ticket.id)
    for changes in ({"title": "No room"}, {"stage_id": "review", "title": "Mixed"}):
        with pytest.raises(ticket_store.TicketEventCapError):
            store.update_ticket(project, ticket.id, actor=ACTOR, **changes)
        assert store.get_ticket(project, ticket.id) == before


@pytest.mark.parametrize("consumer", ["tickets", "events", "outbox"])
def test_invalid_cursors_do_not_query(
    store: Any, project: str, ticket: Any, consumer: str
) -> None:
    """Malformed cursors and outbox position overflow fail before storage access."""
    for number in ("1.5", str(2**63), str(-(2**63) - 1)):
        after = f"{number}:{ticket.id}"
        args = (project,)
        call = store.list_tickets
        if consumer == "events":
            call, args = store.list_events, (project, ticket.id)
        elif consumer == "outbox":
            after = f"0:{project}:{ticket.id}:{number}:{ticket.id}"
            call, args = store.pending_notifications, ((ticket_store.NOTIFICATION_PENDING,),)
        with recorded_statements(engines=[store._engine]) as statements:
            with pytest.raises(TicketStoreError):
                call(*args, after=after)
        assert statements == []
    if consumer == "outbox":
        with pytest.raises(TicketStoreError):
            store.pending_notifications(
                (ticket_store.NOTIFICATION_PENDING,),
                after=f"0:{project}:{ticket.id}:{2**31}:{ticket.id}",
            )


@pytest.mark.parametrize("kind", [None, "bug"])
def test_projection_reads_only_needed_project_settings(
    store: Any, project: str, kind: str | None
) -> None:
    """A projection uses one ticket update and reads project settings only for a kind label."""
    ticket = _create(store, project)
    labels = [] if kind is None else [{"key": "kind", "value": kind}]
    with recorded_statements(engines=[store._engine]) as statements:
        store.update_ticket(project, ticket.id, actor=ACTOR, title="Updated", labels=labels)
    assert sum(sql.startswith("UPDATE project_tickets") for sql in statements) == 1
    assert sum("FROM projects" in sql for sql in statements) == bool(labels)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Lead", "lead"),
        ("orchestrator", "lead"),
        ("CODE reviewer", "role"),
        ("identity:" + "a" * 32, "role"),
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "role"),
        (" Pat@Example.com ", "Pat@Example.com"),
        ("b" * 32, None),
        ("identity:" + "b" * 32, None),
        ("Designer", None),
        ("", None),
        ("@", None),
        ("a@b", None),
        ("identity:" + "a" * 32 + "@x", None),
        ("x@y:z", None),
        ("a@@example.com", None),
        ("a b@example.com", None),
    ],
)
def test_assignee_input_forms(value: str, expected: str | None) -> None:
    """Assignees accept known role aliases and ids or a valid person's email."""
    from omnigent.factory.assignees import identity_assignee, stored_assignee
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID

    roles = Roles({LEAD_IDENTITY_UUID: "Lead", "a" * 32: "Code Reviewer"})
    if expected is None:
        with pytest.raises(OmnigentError) as error:
            stored_assignee(value, roles)
        assert error.value.code == ErrorCode.INVALID_INPUT
    else:
        wanted = {
            "lead": identity_assignee(LEAD_IDENTITY_UUID),
            "role": identity_assignee("a" * 32),
        }
        assert stored_assignee(value, roles) == wanted.get(expected, expected)


@pytest.mark.parametrize("reverse", [False, True])
def test_sqlite_deep_activity_seek(store: Any, project: str, ticket: Any, reverse: bool) -> None:
    """Adding a catch-up bound to a deep cursor keeps the activity seek bounded."""
    if store._dialect != "sqlite":
        pytest.skip("SQLite query-plan and work contract")
    _seed_events(store, ticket, 1900)
    first = store.list_events(project, ticket.id, since_position=1799, limit=1)
    assert first.items[0].position == 1800 and first.next_cursor is not None
    steps = 0
    reads: list[tuple[str, Any]] = []
    raw_connections: set[Any] = set()

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    def measure(conn: Any, _cursor: Any, sql: str, params: Any, *_args: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "FROM project_ticket_events" in sql:
            reads.append((sql, params))
            raw = conn.connection.driver_connection
            raw_connections.add(raw)
            raw.set_progress_handler(tick, 1)

    costs = []
    for since in (None, 0, 1800) if not reverse else (None, 0):
        steps = 0
        sa.event.listen(store._engine, "before_cursor_execute", measure)
        try:
            page = store.list_events(
                project,
                ticket.id,
                after=first.next_cursor,
                since_position=since,
                limit=3,
                newest_first=reverse,
            )
        finally:
            sa.event.remove(store._engine, "before_cursor_execute", measure)
            for raw in raw_connections:
                raw.set_progress_handler(None, 0)
        assert [row.position for row in page.items] == (
            [1799, 1798, 1797] if reverse else [1801, 1802, 1803]
        )
        assert steps > 0
        costs.append(steps)
        sql, params = reads[-1]
        with store._engine.connect() as connection:
            plan = str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
        assert "ix_project_ticket_events_position" in plan
    assert all(cost <= costs[0] * 2 + 200 for cost in costs[1:]), costs


@contextlib.contextmanager
def _hold_concurrent_reads(store: Any, table: str) -> Any:
    """Meet after the read if it is unlocked; otherwise let the lock holder proceed."""
    read = threading.Barrier(2, timeout=1)

    def hold(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT") and f"FROM {table}" in statement:
            with contextlib.suppress(threading.BrokenBarrierError):
                read.wait()

    sa.event.listen(store._engine, "after_cursor_execute", hold)
    try:
        yield
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", hold)


def test_concurrent_first_session_link(store: Any, project: str, ticket: Any) -> None:
    """First links serialize their missing-child reads and retain either writer's note."""
    session_id = uuid.uuid4().hex
    started = threading.Barrier(2, timeout=10)

    def link(note: str | None) -> Any:
        with workspace_scope(0):
            started.wait()
            return store.link_session(project, ticket.id, session_id, involvement=note)

    with _hold_concurrent_reads(store, "project_ticket_sessions"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            linked = list(pool.map(link, ("Reviewed", None)))
    assert all(row is not None and row.session_id == session_id for row in linked)
    [row] = store.ticket_sessions(project, ticket.id).items
    assert row.session_id == session_id and row.involvement == "Reviewed"


@pytest.mark.parametrize("operation", ["create", "move"])
def test_stage_removal_serializes_a_waiting_write(
    service: Any, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """A write started during a stage edit validates the stage after that edit commits."""
    from omnigent.factory import project_settings

    factory, owner = service
    ticket = tickets.create_ticket(factory, owner, title="Keep open")["id"]
    held, started, read, committed = (threading.Event() for _ in range(4))
    lock_stage = project_settings.lock_stage_tickets
    writer_thread: int | None = None

    def hold_edit(*args: Any, **kwargs: Any) -> Any:
        rows = lock_stage(*args, **kwargs)
        held.set()
        assert started.wait(10)
        # An unlocked read finishes here; a locked read waits for this edit's commit.
        read.wait(1)
        return rows

    def before_read(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if threading.get_ident() == writer_thread and (
            "FROM projects" in sql or sql == "BEGIN IMMEDIATE"
        ):
            started.set()

    def after_read(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        if threading.get_ident() == writer_thread and "FROM projects" in sql:
            read.set()
            assert committed.wait(10)

    def write() -> Any:
        nonlocal writer_thread
        writer_thread = threading.get_ident()
        with workspace_scope(0):
            assert held.wait(10)
            try:
                if operation == "create":
                    return tickets.create_ticket(factory, owner, title="New", stage_id="review")
                return tickets.update_ticket(factory, owner, ticket, stage_id="review")
            except OmnigentError as error:
                return error

    monkeypatch.setattr(project_settings, "lock_stage_tickets", hold_edit)
    engine = factory.tickets._engine
    sa.event.listen(engine, "before_cursor_execute", before_read)
    sa.event.listen(engine, "after_cursor_execute", after_read)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(write)
            try:
                factory.settings.update_stages(
                    owner.project.id,
                    actor=ACTOR,
                    document={
                        "stages": [
                            {"id": "open", "name": "Open"},
                            {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
                        ]
                    },
                    moves={"review": "open"},
                )
            finally:
                committed.set()
            result = future.result(timeout=10)
    finally:
        sa.event.remove(engine, "before_cursor_execute", before_read)
        sa.event.remove(engine, "after_cursor_execute", after_read)
    assert isinstance(result, OmnigentError) and result.code == ErrorCode.INVALID_INPUT
    assert factory.tickets.list_tickets(owner.project.id, stage_id="review").items == []
