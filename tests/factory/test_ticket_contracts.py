"""Contract tests for edge cases that HTTP journey tests can't isolate."""

import contextlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from starlette.websockets import WebSocket

from omnigent.db.db_models import SqlProjectTicketEvent, workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import ticket_store, tickets
from omnigent.factory.access import FactoryCaller
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_kinds import project_kinds
from omnigent.factory.ticket_store import (
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketStoreError,
    TicketValueTooLargeError,
)
from omnigent.factory.ticket_updates import SocketTickets, socket_tickets
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ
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


@contextlib.contextmanager
def queries(store: Any) -> Any:
    captured = []

    def capture(
        _conn: Any, _cursor: Any, _sql: Any, _params: Any, context: Any, _many: Any
    ) -> None:
        if context.compiled is not None and isinstance(context.compiled.statement, sa.sql.Select):
            captured.append(context.compiled.statement)

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)


def test_service_writes_require_an_editor_without_an_http_gate(db_uri: str) -> None:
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
        for user in ("viewer@example.test", None):
            reader = FactoryCaller(user, owned, LEVEL_MANAGE if user is None else LEVEL_READ)
            for action, args in (
                (tickets.create_ticket, {"title": "Refused"}),
                (tickets.comment_on_ticket, {"ticket_id": filed["id"], "text": "Refused"}),
                (tickets.update_ticket, {"ticket_id": filed["id"]}),
            ):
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
        tickets.update_ticket(factory, local_owner, filed["id"])
    finally:
        factory.close()


def test_final_updates_require_both_length_and_prose() -> None:
    """A final update needs at least 160 characters and at least 25 words of prose."""
    assert tickets.final_update_problem("we " * 25) is not None
    assert tickets.final_update_problem("x" * 160) is not None
    assert tickets.final_update_problem("people can read this update " * 10) is None


def test_scanner_failure_redacts_the_whole_agent_field(
    monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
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


@pytest.mark.asyncio
async def test_watch_accepts_ten_tickets_and_retries_unsent_frames_without_idle_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ten watches survive failed sends and reads, and idle scans emit no duplicates."""
    listener = []
    runtime = SimpleNamespace(
        on_ticket_events=lambda callback: listener.append(callback) or listener.clear
    )
    watcher = SocketTickets(runtime, ALICE)
    project = uuid.uuid4().hex
    ids = [uuid.uuid4().hex for _ in range(10)]
    positions = dict.fromkeys(ids, 7)
    monkeypatch.setattr(watcher, "_read_positions", lambda *_args: positions)
    try:
        watcher.watch({"tickets": [{"project_id": project, "ticket_id": key} for key in ids]})
        frames = watcher.frames()
        first = await anext(frames)
        await frames.aclose()
        retried = [frame async for frame in watcher.frames()]
        assert len(retried) == 10 and retried[0] == first
        assert [frame async for frame in watcher.frames()] == []
        with monkeypatch.context() as patch:
            patch.setattr(watcher, "_read_positions", lambda *_args: 1 / 0)
            positions[ids[0]] = 8
            assert [frame async for frame in watcher.frames()] == []
        assert [frame["position"] async for frame in watcher.frames()] == [8]
        positions.clear()
        assert len([frame async for frame in watcher.frames()]) == 10
    finally:
        watcher.close()
    assert listener == []


def test_watermarks_and_ticket_lists_are_bounded_and_workspace_scoped(
    store: Any, project: str, ticket: Any
) -> None:
    """Counter reads stay bounded and payload-free, and neither read crosses workspaces."""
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


def test_appends_lock_the_parent_and_listings_bound_their_sql(
    store: Any, project: str, ticket: Any
) -> None:
    """Appends lock counters, and ticket/activity SQL has limits and its MySQL range hint."""
    with queries(store) as captured:
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR)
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


def test_concurrent_appends_keep_positions_and_count_only_comments(
    store: Any, project: str, ticket: Any
) -> None:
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

    with ThreadPoolExecutor(max_workers=2) as pool:
        positions = [position for result in pool.map(append, range(2)) for position in result]
    assert sorted(positions) == list(range(1, 9))
    current = store.get_ticket(project, ticket.id)
    assert (current.comment_count, current.next_event_position) == (4, 9)


def test_child_deletes_are_bounded_and_cleanup_keeps_other_workspaces(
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
        (lambda s, t: ticket_store._page_limit(0, 100), TicketStoreError),
        (lambda s, t: ticket_store._page_limit(101, 100), 100),
        (lambda s, t: ticket_store._cursor_int(str(2**31 - 1), bits=32), 2**31 - 1),
        (lambda s, t: ticket_store.owner_filter_id("BuildBot"), "BuildBot"),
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
def test_store_input_validation_preserves_ids_and_numeric_bounds(
    store: Any, ticket: Any, call: Any, expected: Any
) -> None:
    """Malformed or oversized inputs fail before writes; valid bounds and canonical IDs survive."""
    if isinstance(expected, type):
        with pytest.raises(expected):
            call(store, ticket)
    else:
        assert call(store, ticket) == expected


@pytest.mark.parametrize("outbox", [False, True])
def test_mysql_activity_and_outbox_plans_use_their_range_indexes(
    store: Any, project: str, ticket: Any, outbox: bool
) -> None:
    """MySQL executes sparse activity and outbox pages without a scan or filesort."""
    if store._dialect != "mysql":
        pytest.skip("MySQL execution plans")
    with store._engine.begin() as connection:
        template = dict(
            connection.execute(sa.select(SqlProjectTicketEvent.__table__).limit(1))
            .mappings()
            .one()
        )
        connection.execute(
            sa.insert(SqlProjectTicketEvent.__table__),
            [
                dict(
                    template,
                    id=uuid.uuid4().hex,
                    position=index,
                    notification_state=0 if index >= 999 else 1,
                )
                for index in range(1, 1001)
            ],
        )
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
async def test_agent_sockets_do_not_start_a_ticket_watch(header: str) -> None:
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


def test_writes_racing_a_delete_leave_nothing_behind(
    store: Any,
    project: str,
    ticket: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final locked pass removes child writes that arrive after the initial sweeps."""
    sweep = store._delete_children

    def then_write(model: Any, order: Any, key: Any) -> None:
        sweep(model, order, key)
        assert store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR)
        assert store.link_session(project, ticket.id, uuid.uuid4().hex)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_delete_children", then_write)
        assert store.delete_ticket(project, ticket.id)
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    assert store.get_ticket(project, ticket.id) is None
    assert store.append_event(project, ticket.id, kind="comment", payload={}, actor=ACTOR) is None
    assert store.link_session(project, ticket.id, uuid.uuid4().hex) is None


def test_project_cleanup_sees_children_committed_before_the_ticket_lock(
    store: Any, project: str, db_uri: str
) -> None:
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


def test_project_cleanup_locks_only_the_ticket_it_works_on(
    store: Any, project: str, db_uri: str
) -> None:
    """Cleanup locks the project and one ticket after an unlocked, bounded candidate read."""
    tickets = sorted(
        [_create(store, project, "Large history"), _create(store, project, "Later ticket")],
        key=lambda ticket: ticket.id,
    )
    with store._session("seed_large_history") as session:
        session.execute(
            sa.insert(SqlProjectTicketEvent),
            [
                {
                    "workspace_id": 0,
                    "project_id": project,
                    "ticket_id": tickets[0].id,
                    "id": uuid.uuid4().hex,
                    "position": index + 1,
                    "kind": 2,
                    "payload": {},
                    "created_at": 0,
                    "notification_state": 0,
                }
                for index in range(ticket_store.DELETE_BATCH + 1)
            ],
        )
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.delete_project_ticket_batch(project) == {
            "deleted": 0,
            "removed_rows": ticket_store.DELETE_BATCH,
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


def test_digest_reservations_freeze_overlapping_claims_and_settle_surviving_members(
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
    survivor = next(item for item in pending if item.ticket_id == keeper.id)
    opened = store.notification_event(survivor)
    assert ticket_store.notification_batch(opened) == batch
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


def test_digest_reservations_reject_scope_and_size_errors_without_partial_writes(
    store: Any,
    project: str,
    ticket: Any,
) -> None:
    """Batch guards run before SQL, and a failed seal rolls back every member."""
    import base64
    import random
    from dataclasses import replace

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


def test_singleton_retry_keeps_its_original_recipient(
    store: Any, project: str, ticket: Any
) -> None:
    """Singleton retries preserve the recipient and enforce workspace and author checks."""
    from dataclasses import replace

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


def test_rollback_cleanup_is_scoped_bounded_and_requires_fenced_settled_writers(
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
        ("a" * 65, None, None),
        ("incident", ["incident"], "incident"),
        ("b" * 64, ["b" * 64], "b" * 64),
        ("bug", ["incident"], None),
        ("none", ["none"], "none"),
    ],
)
def test_each_writer_rebuilds_safe_filter_columns_without_changing_labels(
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
        ticket = _create(store, project, requested_by="BuildBot")
        with store._session_immediate("seed_stale_filter_columns") as session:
            row = session.get(SqlProjectTicket, (0, project, ticket.id))
            row.owner_id = row.assignee_id = None
            row.kind = None if expected is not None else "bug"
    with recorded_statements(engines=[store._engine]) as statements:
        if writer == "create":
            ticket = _create(store, project, labels=labels, requested_by="BuildBot")
        elif writer == "update":
            store.update_ticket(project, ticket.id, actor=ACTOR, labels=labels)
        elif writer == "edit":
            store.edit_ticket(
                project,
                ticket.id,
                actor=ACTOR,
                edit=lambda *_args: ticket_store.TicketChange(labels=labels),
            )
        else:
            with store._session_immediate("move_test_ticket") as session:
                row = session.get(SqlProjectTicket, (0, project, ticket.id), with_for_update=True)
                row.labels = labels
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
    with store._session("read_test_filters") as session:
        row = session.execute(
            sa.select(
                SqlProjectTicket.owner_id, SqlProjectTicket.assignee_id, SqlProjectTicket.kind
            ).where(
                SqlProjectTicket.workspace_id == 0,
                SqlProjectTicket.project_id == project,
                SqlProjectTicket.id == ticket.id,
            )
        ).one()
        assert tuple(row) == ("BuildBot", role, expected)
    assert store.get_ticket(project, ticket.id).labels == labels


@pytest.mark.parametrize(
    "assignee",
    [None, "", "Role name", "person@example.test", "a" * 32, "identity:" + "Z" * 32],
)
def test_removed_labels_and_non_role_assignees_clear_plain_columns(
    store: Any,
    project: str,
    ticket: Any,
    assignee: Any,
) -> None:
    """Removing tags clears projections, and person names or emails never become plain role IDs."""
    from omnigent.db.db_models import SqlProjectTicket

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
    with store._session("read_cleared_projections") as session:
        row = session.execute(
            sa.select(SqlProjectTicket.assignee_id, SqlProjectTicket.kind).where(
                SqlProjectTicket.workspace_id == 0,
                SqlProjectTicket.project_id == project,
                SqlProjectTicket.id == ticket.id,
            )
        ).one()
        assert tuple(row) == (None, None)
    assert store.get_ticket(project, ticket.id).labels == labels
