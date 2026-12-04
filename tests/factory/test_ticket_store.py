"""The Factory ticket store: bounded, keyset-paged tickets, activity and linked sessions."""

from __future__ import annotations

import contextlib
import os
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import utils as db_utils
from omnigent.db.db_models import SqlProjectTicketEvent, workspace_scope
from omnigent.factory import ticket_store
from omnigent.factory.ticket_store import (
    ACTOR_LEVEL_CAP_PAYLOAD_KEY,
    HANDOFF_PAYLOAD_KEY,
    NOTIFICATION_AWAITING_WORKER,
    NOTIFICATION_HANDOFF_PENDING,
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    NOTIFICATION_SKIPPED,
    NOTIFICATION_STATES,
    DeleteProgress,
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    TicketEventCapError,
    TicketSession,
    TicketStoreError,
    TicketValueTooLargeError,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

PERSON = EventActor(user_id="owner@example.com")
AGENT = EventActor(session_id=uuid.uuid4().hex, agent_id=uuid.uuid4().hex)


def test_digest_reservations_do_not_overlap_and_settle_once(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())

    ticket = _create(store, project, "Batch")
    deleted_ticket = _create(store, project, "Deleted member")
    events = [
        store.append_event(
            project,
            deleted_ticket.id if number == 1 else ticket.id,
            kind="execution",
            actor=PERSON,
            payload={"number": number},
            notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
        )
        for number in range(3)
    ]
    assert all(event is not None for event in events)
    started = threading.Barrier(2)

    def reserve(selected):
        started.wait(timeout=20)
        return store.reserve_notification_batch(
            selected, session_id="recipient", text="Snapshots: kept text and deleted member text"
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reserve, events[:2])
        second = pool.submit(reserve, list(reversed(events[1:])))
        batches = [
            result for result in (first.result(timeout=30), second.result(timeout=30)) if result
        ]
    assert len(batches) == 1
    batch = batches[0]
    assert len(batch.members) == 2
    pending = store.pending_notifications([ticket_store.NOTIFICATION_BATCH_PENDING]).items
    assert len(pending) == 2
    with store._engine.connect() as connection:
        stored = connection.execute(
            sa.select(sa.type_coerce(SqlProjectTicketEvent.payload, sa.LargeBinary)).where(
                SqlProjectTicketEvent.notification_state == ticket_store.NOTIFICATION_BATCH_PENDING
            )
        )
        assert all(b"Snapshots" not in row[0] for row in stored)
    for member in pending:
        opened = store.notification_event(member)
        assert opened is not None
        assert ticket_store.notification_batch(opened) == batch
    deleted_member = next(member for member in pending if member.ticket_id == deleted_ticket.id)
    assert store.delete_ticket(project, deleted_ticket.id)
    assert store.notification_event(deleted_member) is None
    survivor = next(member for member in pending if member.ticket_id != deleted_ticket.id)
    opened = store.notification_event(survivor)
    assert opened is not None
    assert ticket_store.notification_batch(opened) == batch
    assert "deleted member text" in opened.payload[ticket_store.BATCH_PAYLOAD_KEY]["text"]
    assert store.settle_notification_batch(batch, NOTIFICATION_QUEUED)
    settled = store.notification_event(survivor)
    assert settled is not None and ticket_store.notification_batch(settled) == batch
    assert not store.settle_notification_batch(batch, NOTIFICATION_SKIPPED)
    [remaining] = store.pending_notifications([ticket_store.NOTIFICATION_DIGEST_PENDING]).items
    extra = store.append_event(
        project,
        ticket.id,
        kind="execution",
        actor=PERSON,
        payload={},
        notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
    )
    opened = store.notification_event(remaining)
    assert opened is not None and extra is not None
    last = store.reserve_notification_batch(
        [opened, extra], session_id="recipient", text="Remaining"
    )
    assert last is not None
    assert store.set_notification_state(
        remaining, NOTIFICATION_SKIPPED, expected=ticket_store.NOTIFICATION_BATCH_PENDING
    )
    assert store.settle_notification_batch(last, NOTIFICATION_SKIPPED)
    assert store.pending_notifications([ticket_store.NOTIFICATION_BATCH_PENDING]).items == []


def test_digest_reservations_enforce_scope_author_page_and_envelope_limits(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    import base64
    import random

    ticket = _create(store, project, "Bounds")
    event = store.append_event(
        project,
        ticket.id,
        kind="execution",
        actor=PERSON,
        payload={},
        notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
    )
    assert event is not None
    with _statements(store) as statements:
        for invalid in ([], [event] * 33):
            with pytest.raises(TicketStoreError, match="bound"):
                store.reserve_notification_batch(invalid, session_id="recipient", text="")
        with pytest.raises(TicketValueTooLargeError):
            store.reserve_notification_batch([event], session_id="recipient", text="🦉" * 2049)
        with workspace_scope(7), pytest.raises(ticket_store.EnvelopeWorkspaceError):
            store.reserve_notification_batch([event], session_id="recipient", text="")
    assert statements == []
    other = store.append_event(
        project,
        ticket.id,
        kind="execution",
        actor=EventActor(user_id="other@example.com"),
        payload={},
        notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
    )
    assert other is not None
    with pytest.raises(TicketStoreError, match="author"):
        store.reserve_notification_batch([event, other], session_id="recipient", text="")
    large = store.append_event(
        project,
        ticket.id,
        kind="execution",
        actor=PERSON,
        payload={"text": base64.b64encode(random.Random(0).randbytes(16_000)).decode()},
        notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
    )
    assert large is not None
    with pytest.raises(TicketValueTooLargeError):
        store.reserve_notification_batch(
            [event, large],
            session_id="recipient",
            text=base64.b64encode(random.Random(1).randbytes(6000)).decode(),
        )
    # A failed seal rolls the entire reservation back, including the normal member.
    for member in (event, large):
        opened = store.notification_event(member)
        assert opened is not None
        assert opened.notification_state == ticket_store.NOTIFICATION_DIGEST_PENDING
        assert ticket_store.BATCH_PAYLOAD_KEY not in opened.payload


def test_rollback_cleanup_is_bounded_scoped_and_requires_fenced_settled_writers(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    selected = []
    elsewhere = []
    for workspace, scope in ((0, project), (0, uuid.uuid4().hex), (7, project)):
        with workspace_scope(workspace):
            ticket = _create(store, scope, "Cleanup")
            for number in range(3):
                event = store.append_event(
                    scope,
                    ticket.id,
                    kind="execution",
                    actor=PERSON,
                    payload={"number": number},
                    notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
                )
                assert event is not None
                batch = store.reserve_notification_batch(
                    [event], session_id="recipient", text=f"Frozen {number}"
                )
                assert batch is not None
                if workspace == 0 and scope == project:
                    selected.append((event, batch))
                else:
                    assert store.settle_notification_batch(batch, NOTIFICATION_QUEUED)
                    elsewhere.append(event)
    with _statements(store) as statements, pytest.raises(TicketStoreError, match="fenced"):
        store.cleanup_notification_batches(project)
    assert statements == []
    with pytest.raises(TicketStoreError, match="settle pending"):
        store.cleanup_notification_batches(project, writers_fenced=True)
    for event, batch in selected:
        assert (
            store.notification_event(event).payload[ticket_store.BATCH_PAYLOAD_KEY]
            == batch.metadata
        )
        assert store.settle_notification_batch(batch, NOTIFICATION_QUEUED)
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
        assert opened is not None and ticket_store.BATCH_PAYLOAD_KEY not in opened.payload
        assert opened.notification_state == NOTIFICATION_QUEUED
        assert opened.payload == event.payload
    for event in elsewhere:
        with workspace_scope(event.workspace_id):
            assert ticket_store.BATCH_PAYLOAD_KEY in store.notification_event(event).payload


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyProjectTicketStore:
    return SqlAlchemyProjectTicketStore(db_uri)


@pytest.fixture
def project() -> str:
    return uuid.uuid4().hex


def _create(
    store: SqlAlchemyProjectTicketStore, project: str, title: str, stage: str = "open"
) -> Any:
    return store.create_ticket(
        project, title=title, description=f"{title} details", stage_id=stage, actor=PERSON
    )


def test_activity_watermark_reads_only_the_ticket_counter(
    store: SqlAlchemyProjectTicketStore,
    project: str,
) -> None:
    ticket = _create(store, project, "Slow page")
    second = _create(store, project, "Another page")
    with _statements(store) as statements:
        assert store.newest_position(project, ticket.id) == ticket.next_event_position - 1
        assert store.newest_position(project, uuid.uuid4().hex) is None
        with workspace_scope(99):
            assert store.newest_position(project, ticket.id) is None
        assert store.newest_position(uuid.uuid4().hex, ticket.id) is None
        assert store.newest_positions(project, [ticket.id, second.id]) == {
            ticket.id: ticket.next_event_position - 1,
            second.id: second.next_event_position - 1,
        }
    with _statements(store) as rejected, pytest.raises(ValueError, match="Too many"):
        store.newest_positions(project, [ticket.id] * (ticket_store.EVENT_PAGE_MAX + 1))
    assert rejected == []
    selects = _selects(statements)
    assert len(selects) == 5
    for query in selects:
        assert "project_tickets.next_event_position" in query
        assert "project_ticket_events" not in query
        assert "project_tickets.title" not in query
        assert "project_tickets.description" not in query
        assert "workspace_id =" in query and "project_id =" in query and "id IN" in query


def _pages(fetch: Any) -> list[list[Any]]:
    pages, cursor = [], None
    while True:
        page = fetch(cursor)
        pages.append(page.items)
        if page.next_cursor is None:
            return pages
        cursor = page.next_cursor


@contextlib.contextmanager
def _statements(store: SqlAlchemyProjectTicketStore) -> Iterator[list[str]]:
    """Record every SQL statement the store sends while the block runs."""
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    sa.event.listen(store._engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", record)


def _selects(statements: list[str]) -> list[str]:
    return [
        statement for statement in statements if statement.lstrip().upper().startswith("SELECT")
    ]


def _link_from_two_threads(
    store: SqlAlchemyProjectTicketStore, project: str, ticket_id: str, session_id: str
) -> list[Any]:
    """Link one new session from two threads, holding each after its link lookup.

    Without the ticket's lock, both lookups find nothing and both threads insert. With
    it, the second thread waits on the lock, so the first gives up waiting and goes on.
    """
    looked_up = threading.Barrier(2, timeout=1)
    results: list[Any] = []

    def hold(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "FROM project_ticket_sessions" in statement and "FOR UPDATE" in statement:
            with contextlib.suppress(threading.BrokenBarrierError):
                looked_up.wait()

    def link(involvement: str | None) -> None:
        try:
            with workspace_scope(0):
                results.append(
                    store.link_session(project, ticket_id, session_id, involvement=involvement)
                )
        except Exception as exc:
            results.append(exc)

    threads = [threading.Thread(target=link, args=(note,)) for note in ("Reviewed", None)]
    sa.event.listen(store._engine, "after_cursor_execute", hold)
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", hold)
    return results


def test_a_new_ticket_starts_with_its_created_event(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SerializationFailure(Exception):
        sqlstate = "40001"

    commits = 0
    commit = sa.orm.Session.commit

    def fail_first_commit(session: sa.orm.Session) -> None:
        nonlocal commits
        commits += 1
        if commits == 1:
            # The store has flushed both inserts, but neither has committed.
            assert not session.new
            raise sa.exc.DBAPIError("COMMIT", {}, SerializationFailure(), False)
        commit(session)

    with monkeypatch.context() as retry:
        retry.setattr(db_utils, "is_cockroachdb", lambda dialect: True)
        retry.setattr(sa.orm.Session, "commit", fail_first_commit)
        ticket = store.create_ticket(
            project,
            title="Fix the login",
            description="It times out.",
            stage_id="open",
            actor=PERSON,
            labels=[{"key": "kind", "value": "bug"}],
            related_ids=[uuid.uuid4().hex],
            requested_by="owner@example.com",
            payload={"source": "board"},
        )
    assert commits == 2
    assert [listed.id for listed in store.list_tickets(project).items] == [ticket.id]
    assert store.get_ticket(project, ticket.id) == ticket
    assert ticket.labels == [{"key": "kind", "value": "bug"}] and len(ticket.related_ids) == 1
    assert (ticket.comment_count, ticket.next_event_position) == (0, 1)
    [created] = store.list_events(project, ticket.id).items
    assert (created.position, created.kind, created.payload) == (0, "created", {"source": "board"})
    assert created.actor == PERSON and created.notification_state == NOTIFICATION_PENDING


def test_tickets_list_newest_first_per_project_and_stage_in_bounded_pages(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    made = [
        _create(store, project, f"t{index}", "open" if index % 2 else "review")
        for index in range(7)
    ]
    _create(store, uuid.uuid4().hex, "another project")
    expected = sorted(made, key=lambda ticket: (ticket.created_at, ticket.id), reverse=True)

    pages = _pages(lambda after: store.list_tickets(project, after=after, limit=3))
    assert [len(page) for page in pages] == [3, 3, 1]
    assert [ticket.id for page in pages for ticket in page] == [ticket.id for ticket in expected]
    in_review = _pages(
        lambda after: store.list_tickets(project, stage_id="review", after=after, limit=2)
    )
    assert [ticket.id for page in in_review for ticket in page] == [
        ticket.id for ticket in expected if ticket.stage_id == "review"
    ]
    # A page never exceeds the store's maximum.
    assert len(store.list_tickets(project, limit=10_000).items) == 7
    with pytest.raises(TicketStoreError):
        store.list_tickets(project, limit=0)


def test_a_page_limit_is_clamped_to_its_maximum() -> None:
    limits = (1, 99, 100, 101, 10_000)
    assert [ticket_store._page_limit(limit, 100) for limit in limits] == [1, 99, 100, 100, 100]
    with pytest.raises(TicketStoreError):
        ticket_store._page_limit(0, 100)


def test_an_update_changes_fields_and_records_an_event(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Draft")
    updated = store.update_ticket(
        project,
        ticket.id,
        actor=AGENT,
        title="Final",
        stage_id="review",
        payload={"moved": "review"},
    )
    assert updated is not None and (updated.title, updated.stage_id) == ("Final", "review")
    assert updated.description == ticket.description and updated.next_event_position == 2
    latest = store.latest_event(project, ticket.id, "updated")
    assert latest is not None and latest.payload == {"moved": "review"} and latest.actor == AGENT
    assert store.update_ticket(project, uuid.uuid4().hex, actor=PERSON, title="x") is None


def test_an_edit_chooses_its_change_from_the_locked_ticket(
    db_uri: str, store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Edit")
    seen: list[Any] = []

    def edit(locked: Any, current: Any, _latest: Any) -> TicketChange:
        seen.append((locked, current.title))
        return TicketChange(
            title="Edited",
            latest_update="Edited it",
            payload={"changes": {"title": "Edited"}},
            comment={"text": "why"},
        )

    written = store.edit_ticket(project, ticket.id, actor=PERSON, edit=edit)
    assert written is not None and seen == [(None, "Edit")]
    edited, events = written
    assert (edited.title, edited.latest_update, edited.comment_count) == ("Edited", "Edited it", 1)
    assert [(event.kind, event.position) for event in events] == [("updated", 1), ("comment", 2)]
    # A change to the current values records nothing.
    with recorded_statements(engines=[store._engine]) as statements:
        unchanged = store.edit_ticket(
            project, ticket.id, actor=PERSON, edit=lambda *_: TicketChange(title="Edited")
        )
    assert unchanged == (edited, [])
    assert not any(statement.startswith("UPDATE project_tickets") for statement in statements)
    assert store.edit_ticket(project, uuid.uuid4().hex, actor=PERSON, edit=edit) is None

    # Locking the project needs its row, and passes it to the edit.
    assert (
        store.edit_ticket(project, ticket.id, actor=PERSON, edit=edit, lock_project=True) is None
    )
    SqlAlchemyProjectStore(db_uri).create(project, "Board", "owner@example.com")

    def into_named_stage(locked: Any, _ticket: Any, _latest: Any) -> TicketChange:
        return TicketChange(stage_id=locked.name.lower())

    moved = store.edit_ticket(
        project, ticket.id, actor=PERSON, edit=into_named_stage, lock_project=True
    )
    assert moved is not None and moved[0].stage_id == "board"

    def choose(locked: Any) -> tuple[str, dict[str, Any]]:
        return "review", {"stage": locked.id}

    chosen = store.create_ticket(
        project,
        title="Chosen",
        description="",
        actor=PERSON,
        choose_stage=choose,
        payload={"title": "Chosen"},
    )
    assert chosen.stage_id == "review"
    [created] = store.list_events(project, chosen.id).items
    assert created.payload == {"title": "Chosen", "stage": project}
    with pytest.raises(TicketStoreError):
        store.create_ticket(project, title="t", description="", actor=PERSON)
    with pytest.raises(TicketStoreError):
        store.create_ticket(
            project, title="t", description="", actor=PERSON, stage_id="open", choose_stage=choose
        )
    for listing in (
        store.list_tickets,
        lambda *_, **kw: store.list_events(project, ticket.id, **kw),
    ):
        with pytest.raises(TicketStoreError):
            listing(project, after="x:y")


def test_public_event_payload_filters_private_metadata_before_store_decoding() -> None:
    payload = {
        "text": "Ready for review",
        ACTOR_LEVEL_CAP_PAYLOAD_KEY: LEVEL_EDIT,
        HANDOFF_PAYLOAD_KEY: {"private": True},
        ticket_store.BATCH_PAYLOAD_KEY: {"private": True},
    }
    event = ticket_store.TicketEvent(
        workspace_id=0,
        project_id="project",
        ticket_id="ticket",
        id="event",
        position=0,
        kind="comment",
        actor=PERSON,
        payload=payload,
        created_at=0,
        notification_state=NOTIFICATION_PENDING,
    )
    assert ACTOR_LEVEL_CAP_PAYLOAD_KEY in event.payload
    assert ticket_store.public_event_payload(event) == {"text": "Ready for review"}
    assert event.payload == payload and ACTOR_LEVEL_CAP_PAYLOAD_KEY in event.payload


def test_events_take_consecutive_positions_and_count_comments(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Chatty")
    # A payload can't add a cap or drop the actor's cap.
    actors = [
        (PERSON, LEVEL_READ, None),
        (
            EventActor(user_id=PERSON.user_id, session_id=AGENT.session_id, level_cap=LEVEL_EDIT),
            None,
            LEVEL_EDIT,
        ),
    ]
    for index in range(5):
        actor, written, kept = actors[index % 2]
        event = store.append_event(
            project,
            ticket.id,
            kind="comment" if index % 2 == 0 else "execution",
            payload={"text": f"note {index}", ACTOR_LEVEL_CAP_PAYLOAD_KEY: written},
            actor=actor,
            latest_update=f"note {index}",
        )
        assert event is not None and event.position == index + 1
        stored = store.list_events(project, ticket.id, limit=1, newest_first=True).items[0]
        assert stored.actor.level_cap == kept
        assert stored.payload == {"text": f"note {index}"}
    current = store.get_ticket(project, ticket.id)
    assert current is not None and (current.comment_count, current.latest_update) == (3, "note 4")
    pages = _pages(lambda after: store.list_events(project, ticket.id, after=after, limit=2))
    assert [event.position for page in pages for event in page] == list(range(6))
    with _statements(store) as statements:
        backwards = _pages(
            lambda after: store.list_events(
                project, ticket.id, after=after, limit=2, newest_first=True
            )
        )
    assert [event.position for page in backwards for event in page] == list(reversed(range(6)))
    assert len(_selects(statements)) == 3
    assert all(
        "LIMIT" in statement.upper() and "DESC" in statement.upper()
        for statement in _selects(statements)
    )
    cursor = store.list_events(project, ticket.id, limit=2).next_cursor
    assert cursor is not None
    for boundary in (0, 1, 2, 5, 6):
        for start_after, cursor_position in ((None, -1), (cursor, 1)):
            caught_up = _pages(
                lambda after, start_after=start_after, boundary=boundary: store.list_events(
                    project,
                    ticket.id,
                    after=after if after is not None else start_after,
                    limit=2,
                    since_position=boundary,
                )
            )
            assert [event.position for page in caught_up for event in page] == list(
                range(max(boundary, cursor_position) + 1, 6)
            )
    reverse_cursor = store.list_events(project, ticket.id, limit=2, newest_first=True).next_cursor
    assert reverse_cursor is not None
    for boundary in (0, 2, 4, 5, 6):
        for start_after, cursor_position in ((None, 6), (reverse_cursor, 4)):
            caught_up = _pages(
                lambda after, start_after=start_after, boundary=boundary: store.list_events(
                    project,
                    ticket.id,
                    after=after if after is not None else start_after,
                    limit=2,
                    since_position=boundary,
                    newest_first=True,
                )
            )
            assert [event.position for page in caught_up for event in page] == list(
                range(min(cursor_position, 6) - 1, boundary, -1)
            )
    latest = store.latest_event(project, ticket.id, "comment")
    assert latest is not None and latest.payload == {"text": "note 4"}
    with pytest.raises(TicketStoreError):
        store.append_event(project, ticket.id, kind="nonsense", payload={}, actor=PERSON)

    with pytest.raises(TicketStoreError, match="cursor"):
        store.list_events(project, ticket.id, since_position=6, after="invalid")
    with pytest.raises(TicketStoreError, match="cursor"):
        store.list_events(project, ticket.id, since_position=6, after="invalid", newest_first=True)
    if store._dialect == "sqlite":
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
                    dict(template, id=uuid.uuid4().hex, position=position)
                    for position in range(6, 1901)
                ],
            )
        deep = store.list_events(project, ticket.id, since_position=1799, limit=1)
        assert deep.items[0].position == 1800 and deep.next_cursor is not None
        instructions: list[int] = []
        connections: set[Any] = set()
        reads: list[tuple[str, Any]] = []

        def capture(
            connection: Any, cursor: Any, statement: str, parameters: Any, *args: Any
        ) -> None:
            if (
                statement.lstrip().upper().startswith("SELECT")
                and "project_ticket_events" in statement
            ):
                reads.append((statement, parameters))
                raw = connection.connection.driver_connection
                connections.add(raw)
                raw.set_progress_handler(lambda: instructions.append(1) or 0, 1)

        def measured_page(
            boundary: int | None, *, newest_first: bool = False
        ) -> tuple[list[int], int, str]:
            instructions.clear()
            reads.clear()
            sa.event.listen(store._engine, "before_cursor_execute", capture)
            try:
                page = store.list_events(
                    project,
                    ticket.id,
                    after=deep.next_cursor,
                    since_position=boundary,
                    limit=3,
                    newest_first=newest_first,
                )
                assert instructions, "Instrument the connection used by the store"
                positions = [item.position for item in page.items]
                steps = len(instructions)
            finally:
                sa.event.remove(store._engine, "before_cursor_execute", capture)
                for raw in connections:
                    raw.set_progress_handler(None, 0)
            with store._engine.connect() as connection:
                plan = str(
                    connection.exec_driver_sql(
                        "EXPLAIN QUERY PLAN " + reads[0][0], reads[0][1]
                    ).all()
                )
            return positions, steps, plan

        baseline, baseline_steps, _ = measured_page(None)
        continued, continued_steps, continued_plan = measured_page(0)
        equal, equal_steps, equal_plan = measured_page(1800)
        assert baseline == continued == equal == [1801, 1802, 1803]
        assert "ix_project_ticket_events_position" in continued_plan
        assert "ix_project_ticket_events_position" in equal_plan
        assert continued_steps <= baseline_steps * 2 + 200, (
            baseline_steps,
            continued_steps,
            continued_plan,
        )
        assert equal_steps <= baseline_steps * 2 + 200, (baseline_steps, equal_steps, equal_plan)
        reverse_baseline, reverse_steps, _ = measured_page(None, newest_first=True)
        reverse_bounded, bounded_steps, bounded_plan = measured_page(0, newest_first=True)
        assert reverse_baseline == reverse_bounded == [1799, 1798, 1797]
        assert bounded_steps <= reverse_steps * 2 + 200, (
            reverse_steps,
            bounded_steps,
            bounded_plan,
        )

    # Corrupt persisted provenance after the normal write path has set the actor cap.
    from omnigent.db.db_models import PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES
    from omnigent.db.envelope import seal_envelopes

    damaged = seal_envelopes(
        0,
        [{"text": "note 4", ACTOR_LEVEL_CAP_PAYLOAD_KEY: "editor"}],
        max_stored_bytes=PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
        domain="factory",
    )[0]
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.ticket_id == ticket.id,
                SqlProjectTicketEvent.id == latest.id,
            )
            .values(payload=sa.type_coerce(damaged, sa.LargeBinary))
        )
    decoded = store.latest_event(project, ticket.id, "comment")
    assert decoded is not None and decoded.actor.level_cap == 0
    assert decoded.payload == {"text": "note 4"}
    assert ticket_store.public_event_payload(decoded) == {"text": "note 4"}


def test_concurrent_appends_keep_positions_and_comment_counts(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Concurrent comments")
    started = threading.Barrier(2, timeout=10)
    looked_up = threading.Barrier(2, timeout=1)
    errors: list[Exception] = []
    results: list[Any] = []
    results_lock = threading.Lock()

    def hold(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        # Without the parent lock, both writers read the same counters before updating.
        # With it, the second reader waits until the first transaction commits.
        if statement.lstrip().upper().startswith("SELECT") and "FROM project_tickets" in statement:
            with contextlib.suppress(threading.BrokenBarrierError):
                looked_up.wait()

    def append_comments(writer: int) -> None:
        try:
            with workspace_scope(0):
                started.wait()
                for index in range(5):
                    event = store.append_event(
                        project,
                        ticket.id,
                        kind="comment",
                        payload={"writer": writer, "index": index},
                        actor=PERSON,
                    )
                    with results_lock:
                        results.append(event)
        except Exception as exc:
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=append_comments, args=(writer,)) for writer in range(2)]
    sa.event.listen(store._engine, "after_cursor_execute", hold)
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert all(not thread.is_alive() for thread in threads)
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", hold)
    assert errors == []
    assert len(results) == 10 and all(event is not None for event in results)
    assert sorted(event.position for event in results) == list(range(1, 11))
    events = store.list_events(project, ticket.id).items
    assert [event.position for event in events] == list(range(11))
    assert len({event.id for event in events}) == 11
    assert {(event.payload["writer"], event.payload["index"]) for event in events[1:]} == {
        (writer, index) for writer in range(2) for index in range(5)
    }
    current = store.get_ticket(project, ticket.id)
    assert current is not None
    assert (current.comment_count, current.next_event_position) == (10, 11)


def test_a_ticket_keeps_a_bounded_number_of_events(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ticket_store, "TICKET_EVENT_CAP", 5)
    monkeypatch.setattr(ticket_store, "STAGE_MOVE_RESERVE", 2)
    ticket = _create(store, project, "Capped")
    store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON)
    store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON)
    # Other events stop short of the cap; the reserve is kept for stage moves.
    with pytest.raises(TicketEventCapError):
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON)
    with pytest.raises(TicketEventCapError):
        store.update_ticket(project, ticket.id, actor=PERSON, title="no room")
    with pytest.raises(TicketEventCapError):
        store.update_ticket(project, ticket.id, actor=PERSON, stage_id="open", title="same")
    # Only a move on its own uses the reserve; one that also edits fields doesn't.
    with pytest.raises(TicketEventCapError):
        store.update_ticket(project, ticket.id, actor=PERSON, stage_id="review", title="both")
    for stage in ("review", "done"):
        moved = store.update_ticket(project, ticket.id, actor=PERSON, stage_id=stage)
        assert moved is not None and moved.stage_id == stage
    with pytest.raises(TicketEventCapError):
        store.update_ticket(project, ticket.id, actor=PERSON, stage_id="open")
    current = store.get_ticket(project, ticket.id)
    assert current is not None and current.next_event_position == 5
    assert (current.title, current.stage_id) == ("Capped", "done")


def test_malformed_ids_are_refused_as_ids(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Ids")
    for bad in ("not-an-id", "g" * 32):
        with pytest.raises(TicketStoreError) as refused:
            store.create_ticket(bad, title="x", description="", stage_id="open", actor=PERSON)
        assert not isinstance(refused.value, TicketValueTooLargeError)
        assert store.get_ticket(project, bad) is None
        assert store.update_ticket(project, bad, actor=PERSON, title="x") is None
        assert store.unlink_session(project, ticket.id, bad) is False
        for call in (
            lambda bad=bad: store.update_ticket(
                project, ticket.id, actor=PERSON, related_ids=[bad]
            ),
            lambda bad=bad: store.append_event(
                project, ticket.id, kind="comment", payload={}, actor=EventActor(session_id=bad)
            ),
            lambda bad=bad: store.link_session(project, ticket.id, bad),
        ):
            with pytest.raises(TicketStoreError) as refused:
                call()
            assert not isinstance(refused.value, TicketValueTooLargeError)
    current = store.get_ticket(project, ticket.id)
    assert current is not None and current.next_event_position == 1


def test_oversized_values_are_refused(store: SqlAlchemyProjectTicketStore, project: str) -> None:
    with pytest.raises(TicketValueTooLargeError):
        store.create_ticket(
            project, title="x" * 2000, description="", stage_id="open", actor=PERSON
        )
    related = [uuid.uuid4().hex]
    ticket = store.create_ticket(
        project, title="Small", description="", stage_id="open", actor=PERSON, related_ids=related
    )
    with pytest.raises(TicketValueTooLargeError):
        store.append_event(
            project,
            ticket.id,
            kind="comment",
            payload={"text": os.urandom(20_000).hex()},
            actor=PERSON,
        )
    with pytest.raises(TicketStoreError):
        store.update_ticket(project, ticket.id, actor=PERSON, related_ids=[uuid.uuid4().hex] * 33)

    # Whitespace can leave fewer than 16 decoded bytes despite a 32-character input.
    for bad_id in ("abcd", "ab" * 15 + "  ", "  " + "ab" * 15, " " * 32):
        malformed = [bad_id, uuid.uuid4().hex]
        with pytest.raises(TicketStoreError, match="related ticket is not an id"):
            store.create_ticket(
                project,
                title="Bad",
                description="",
                stage_id="open",
                actor=PERSON,
                related_ids=malformed,
            )
        with pytest.raises(TicketStoreError, match="related ticket is not an id"):
            store.update_ticket(project, ticket.id, actor=PERSON, related_ids=malformed)
        assert store.get_ticket(project, ticket.id) == ticket
    with pytest.raises(TicketStoreError, match="session is not an id"):
        store.link_session(project, ticket.id, "abcd")
    assert store.get_ticket(project, "abcd") is None
    assert [listed.id for listed in store.list_tickets(project).items] == [ticket.id]
    assert [event.kind for event in store.list_events(project, ticket.id).items] == ["created"]
    outbox = store.pending_notifications(tuple(NOTIFICATION_STATES)).items
    assert [event.ticket_id for event in outbox] == [ticket.id]


@pytest.mark.parametrize("field", ["session", "agent"])
@pytest.mark.parametrize("bad_id", ["abcd", "ab" * 15 + "  ", ""])
def test_malformed_actor_id_is_an_id_error(
    store: SqlAlchemyProjectTicketStore, project: str, bad_id: str, field: str
) -> None:
    actor = EventActor(**{f"{field}_id": bad_id})
    with pytest.raises(TicketStoreError, match=rf"^{field} is not an id$") as error:
        store.create_ticket(
            project, title="Bad actor", description="", stage_id="open", actor=actor
        )
    assert not isinstance(error.value, TicketValueTooLargeError)
    assert store.list_tickets(project).items == []
    ticket = _create(store, project, "Valid actor")
    with pytest.raises(TicketStoreError, match=rf"^{field} is not an id$"):
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=actor)
    with pytest.raises(TicketStoreError, match=rf"^{field} is not an id$"):
        store.update_ticket(project, ticket.id, title="Changed", actor=actor)
    assert store.get_ticket(project, ticket.id) == ticket
    assert len(store.list_events(project, ticket.id).items) == 1


def test_other_binding_value_errors_are_not_size_errors() -> None:
    error = sa.exc.StatementError("binding failed", None, None, ValueError("invalid value"))

    def write() -> None:
        raise error

    with pytest.raises(sa.exc.StatementError) as caught:
        ticket_store._sized(write)
    assert caught.value is error


@pytest.mark.parametrize("bad_number", ["abc", "", "1.5", str(1 << 63), str(-(1 << 63) - 1)])
def test_malformed_numeric_cursors(
    store: SqlAlchemyProjectTicketStore, project: str, bad_number: str
) -> None:
    ticket = _create(store, project, "Cursor validation")
    with _statements(store) as statements:
        for cursor in ("wrong-parts", f"{bad_number}:{ticket.id}"):
            with pytest.raises(TicketStoreError, match=r"^malformed cursor$"):
                store.list_tickets(project, after=cursor)
            with pytest.raises(TicketStoreError, match=r"^malformed cursor$"):
                store.list_events(project, ticket.id, after=cursor)
        for cursor in (
            "wrong-parts",
            f"{bad_number}:{project}:{ticket.id}:0:{ticket.id}",
            f"0:{project}:{ticket.id}:{bad_number}:{ticket.id}",
        ):
            with pytest.raises(TicketStoreError, match=r"^malformed cursor$"):
                store.pending_notifications((NOTIFICATION_PENDING,), after=cursor)
    assert statements == []


@pytest.mark.parametrize("position", [1 << 31, -(1 << 31) - 1])
def test_cursor_positions_must_fit_a_signed_32_bit_integer(
    store: SqlAlchemyProjectTicketStore, project: str, position: int
) -> None:
    ticket = _create(store, project, "Position range")
    with _statements(store) as statements:
        with pytest.raises(TicketStoreError, match=r"^malformed cursor$"):
            store.list_events(project, ticket.id, after=f"{position}:{ticket.id}")
        with pytest.raises(TicketStoreError, match=r"^malformed cursor$"):
            store.pending_notifications(
                (NOTIFICATION_PENDING,), after=f"0:{project}:{ticket.id}:{position}:{ticket.id}"
            )
    assert statements == []


def test_cursor_maximum_values_are_accepted(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Cursor boundaries")
    max_timestamp = (1 << 63) - 1
    max_position = (1 << 31) - 1
    assert store.list_tickets(project, after=f"{max_timestamp}:{ticket.id}").items == [ticket]
    assert store.list_events(project, ticket.id, after=f"{max_position}:{ticket.id}").items == []
    assert (
        store.pending_notifications(
            (NOTIFICATION_PENDING,),
            after=f"0:{project}:{ticket.id}:{max_position}:{ticket.id}",
        ).items
        == []
    )


def test_tickets_are_scoped_to_their_workspace(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    with workspace_scope(1):
        ticket = _create(store, project, "Workspace one")
    with workspace_scope(2):
        assert store.get_ticket(project, ticket.id) is None
        assert store.list_tickets(project).items == []
        assert store.list_events(project, ticket.id).items == []
        assert (
            store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON)
            is None
        )
    with workspace_scope(1):
        assert store.get_ticket(project, ticket.id) is not None


def test_the_delivery_outbox_reads_states_across_workspaces_in_key_order(
    store: SqlAlchemyProjectTicketStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = []
    for workspace in (2, 1):
        with workspace_scope(workspace):
            project = uuid.uuid4().hex
            ticket = _create(store, project, f"w{workspace}")
            events.append(store.list_events(project, ticket.id).items[0])
            for state in (NOTIFICATION_QUEUED, ticket_store.NOTIFICATION_DIGEST_PENDING):
                event = store.append_event(
                    project,
                    ticket.id,
                    kind="comment",
                    payload={},
                    actor=PERSON,
                    notification_state=state,
                )
                assert event is not None
                events.append(event)
            store.append_event(
                project,
                ticket.id,
                kind="comment",
                payload={},
                actor=PERSON,
                notification_state=NOTIFICATION_SKIPPED,
            )
    wanted = (NOTIFICATION_PENDING, NOTIFICATION_QUEUED, ticket_store.NOTIFICATION_DIGEST_PENDING)
    expected = sorted(
        events,
        key=lambda event: (
            event.workspace_id,
            event.project_id,
            event.ticket_id,
            event.position,
            event.id,
        ),
    )
    pages = _pages(lambda after: store.pending_notifications(wanted, after=after, limit=3))
    assert [len(page) for page in pages] == [3, 3]
    assert [event.id for page in pages for event in page] == [event.id for event in expected]

    # Move a row between state scans so both result sets include its full key.
    # Use the reader's transaction to exercise this on every isolation level.
    session_maker = store._session

    @contextlib.contextmanager
    def move_between_scans(query_name: str) -> Iterator[sa.orm.Session]:
        with session_maker(query_name) as session:
            execute = session.execute
            scans = 0

            def execute_then_move(statement: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal scans
                scans += 1
                if scans == 2:
                    moved = expected[0]
                    execute(
                        sa.update(SqlProjectTicketEvent)
                        .where(
                            SqlProjectTicketEvent.workspace_id == moved.workspace_id,
                            SqlProjectTicketEvent.project_id == moved.project_id,
                            SqlProjectTicketEvent.ticket_id == moved.ticket_id,
                            SqlProjectTicketEvent.id == moved.id,
                        )
                        .values(notification_state=NOTIFICATION_QUEUED)
                    )
                return execute(statement, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(session, "execute", execute_then_move)
                yield session

    with monkeypatch.context() as patch:
        patch.setattr(store, "_session", move_between_scans)
        raced = store.pending_notifications(wanted, limit=3)
    assert [event.id for event in raced.items] == [event.id for event in expected[:3]]
    assert raced.next_cursor is not None
    assert [
        event.id for event in store.pending_notifications(wanted, after=raced.next_cursor).items
    ] == [event.id for event in expected[3:]]
    assert store.set_notification_state(expected[0], NOTIFICATION_PENDING)

    first = expected[0]
    assert first.notification_state == NOTIFICATION_PENDING
    # A matching expected state moves the event; a stale one then leaves it in place.
    assert (
        store.set_notification_state(first, NOTIFICATION_QUEUED, expected=NOTIFICATION_PENDING)
        is True
    )
    assert (
        store.set_notification_state(first, NOTIFICATION_SKIPPED, expected=NOTIFICATION_PENDING)
        is False
    )
    queued = store.pending_notifications((NOTIFICATION_QUEUED,)).items
    assert [event.notification_state for event in queued if event.id == first.id] == [
        NOTIFICATION_QUEUED
    ]
    assert store.set_notification_state(first, NOTIFICATION_SKIPPED) is True
    remaining = store.pending_notifications(wanted).items
    assert (
        first.id not in {event.id for event in remaining} and len(remaining) == len(expected) - 1
    )

    with workspace_scope(first.workspace_id):
        assert store.set_notification_state(
            first, NOTIFICATION_AWAITING_WORKER, expected=NOTIFICATION_SKIPPED
        )
        assert first.id in {
            event.id
            for event in store.pending_notifications((NOTIFICATION_AWAITING_WORKER,)).items
        }
        assert store.set_notification_state(
            first,
            NOTIFICATION_HANDOFF_PENDING,
            expected=NOTIFICATION_AWAITING_WORKER,
            worker_session_ids=[],
        )
        assert not store.set_notification_state(
            first, NOTIFICATION_AWAITING_WORKER, expected=NOTIFICATION_SKIPPED
        )
        assert first.id in {
            event.id
            for event in store.pending_notifications((NOTIFICATION_HANDOFF_PENDING,)).items
        }
        assert store.set_notification_state(
            first, NOTIFICATION_AWAITING_WORKER, expected=NOTIFICATION_HANDOFF_PENDING
        )
        assert first.id in {
            event.id for event in store.pending_notifications((NOTIFICATION_QUEUED,)).items
        }

    # States outside the fixed set are refused before any query, on reads and writes.
    with _statements(store) as statements:
        for refused in (
            lambda: store.pending_notifications((NOTIFICATION_PENDING, 99)),
            lambda: store.set_notification_state(first, 99),
            lambda: store.set_notification_state(first, NOTIFICATION_QUEUED, expected=-1),
            lambda: store.append_event(
                first.project_id,
                first.ticket_id,
                kind="comment",
                payload={},
                actor=PERSON,
                notification_state=99,
            ),
        ):
            with pytest.raises(TicketStoreError, match="unknown notification state"):
                refused()
    assert statements == []
    # Each supported state costs one query, however often it repeats.
    with _statements(store) as statements:
        store.pending_notifications(tuple(NOTIFICATION_STATES) * 3, limit=1)
    assert len(_selects(statements)) == len(NOTIFICATION_STATES)


@pytest.mark.parametrize("query_kind", ["outbox", "reverse_activity"])
def test_mysql_event_queries_use_indexes(
    store: SqlAlchemyProjectTicketStore, project: str, query_kind: str
) -> None:
    if store._dialect != "mysql":
        pytest.skip("This plan regression requires MySQL 8.")

    ticket = _create(store, project, "Sparse outbox")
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
                    position=position,
                    notification_state=(
                        NOTIFICATION_PENDING if position >= 999 else NOTIFICATION_QUEUED
                    ),
                )
                for position in range(1, 1001)
            ],
        )
    plans: list[dict[str, Any]] = []

    def explain(connection: Any, cursor: Any, statement: str, parameters: Any, *args: Any) -> None:
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "project_ticket_events" in statement
        ):
            with connection.connection.cursor() as probe:
                # Do not refresh statistics: the hint must also hold with stale statistics.
                probe.execute("EXPLAIN " + statement, parameters)
                names = [column[0] for column in probe.description]
                plans.extend(dict(zip(names, row, strict=True)) for row in probe.fetchall())

    sa.event.listen(store._engine, "before_cursor_execute", explain)
    try:
        if query_kind == "outbox":
            first = store.pending_notifications((NOTIFICATION_PENDING,), limit=1)
            assert first.items[0].ticket_id == ticket.id and first.items[0].position == 0
            assert first.next_cursor is not None
            continued = store.pending_notifications(
                (NOTIFICATION_PENDING,), after=first.next_cursor, limit=1
            )
        else:
            first = store.list_events(project, ticket.id, newest_first=True, limit=1)
            assert first.items[0].position == 1000
            assert first.next_cursor is not None
            continued = store.list_events(
                project, ticket.id, newest_first=True, after=first.next_cursor, limit=1
            )
        assert [event.position for event in continued.items] == [999]
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", explain)
    assert len(plans) == 2
    print(f"MySQL {query_kind} EXPLAIN: {plans!r}")
    for plan in plans:
        expected_index = "ix_project_ticket_events_position"
        if query_kind == "outbox":
            expected_index = "ix_project_ticket_events_notification"
        # The hint must hold even when another plan looks cheaper.
        assert plan["possible_keys"] == expected_index, plan
        assert plan["key"] == expected_index, plan
        assert plan["type"] in ("ref", "range"), plan
        assert "filesort" not in (plan["Extra"] or "").lower(), plan


def test_a_reply_settles_one_bounded_page_of_handoffs_in_each_state(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    monkeypatch.setattr(ticket_store, "EVENT_PAGE_MAX", 2)
    ticket = _create(store, project, "Handoffs")
    worker, other = uuid.uuid4().hex, uuid.uuid4().hex
    events = {}

    def handoff(to: str, state: int) -> str:
        event = store.append_event(
            project, ticket.id, kind="comment", payload={"text": "Why?"}, actor=PERSON
        )
        assert event is not None
        assert store.set_notification_state(
            event, NOTIFICATION_HANDOFF_PENDING, worker_session_ids=[to]
        )
        assert store.set_notification_state(event, state)
        events[event.id] = event
        return event.id

    # More than a page in each state, oldest first, with another session's handoffs
    # among the worker's.
    w1, w2 = (handoff(worker, NOTIFICATION_AWAITING_WORKER) for _ in range(2))
    o1 = handoff(other, NOTIFICATION_AWAITING_WORKER)
    w3 = handoff(worker, NOTIFICATION_AWAITING_WORKER)
    o2 = handoff(other, NOTIFICATION_HANDOFF_PENDING)
    w4 = handoff(worker, NOTIFICATION_HANDOFF_PENDING)
    o3 = handoff(other, NOTIFICATION_HANDOFF_PENDING)

    def reply(by: str) -> list[str]:
        def edit(*_: Any) -> TicketChange:
            return TicketChange(comment={"text": "Answered."}, settles_handoffs_for=by)

        def refuse_single(_value: bytes) -> Any:
            pytest.fail("reply autoflushed an unbatched envelope")

        with monkeypatch.context() as patch, _statements(store) as statements:
            patch.setattr(cipher, "encrypt", refuse_single)
            assert store.edit_ticket(project, ticket.id, actor=AGENT, edit=edit) is not None
        return [s for s in _selects(statements) if "notification_state" in s]

    def handoffs() -> dict[str, tuple[int, list[str]]]:
        """Each handed-off comment's state and the sessions it still waits on."""
        return {
            event.id: (event.notification_state, event.payload[HANDOFF_PAYLOAD_KEY]["pending"])
            for page in _pages(lambda cursor: store.list_events(project, ticket.id, after=cursor))
            for event in page
            if HANDOFF_PAYLOAD_KEY in event.payload
        }

    before_ticket = store.get_ticket(project, ticket.id)
    before_events = _pages(lambda cursor: store.list_events(project, ticket.id, after=cursor))
    before_handoffs = handoffs()
    select_rows = ticket_store.select_envelope_rows

    def fail_handoff_page(session: Any, statement: Any, model: Any) -> Any:
        if model is ticket_store.SqlProjectTicketEvent:
            inserted = session.scalar(
                sa.select(sa.func.count()).select_from(model).where(model.ticket_id == ticket.id)
            )
            assert inserted == sum(len(page) for page in before_events) + 1
            with monkeypatch.context() as patch:
                patch.setattr(cipher, "failure", "decrypt")
                return select_rows(session, statement, model)
        return select_rows(session, statement, model)

    with monkeypatch.context() as patch:
        patch.setattr(ticket_store, "select_envelope_rows", fail_handoff_page)
        with pytest.raises(envelope.EnvelopeCipherUnavailableError):
            reply(worker)
    assert store.get_ticket(project, ticket.id) == before_ticket
    assert (
        _pages(lambda cursor: store.list_events(project, ticket.id, after=cursor)) == before_events
    )
    assert handoffs() == before_handoffs

    awaiting, pending, done = (
        NOTIFICATION_AWAITING_WORKER,
        NOTIFICATION_HANDOFF_PENDING,
        (NOTIFICATION_QUEUED, []),
    )
    # The reply reads one bounded page of each state, newest first, in its own
    # transaction, and settles the worker's handoffs on those pages only.
    reads = reply(worker)
    assert len(reads) == 2 and all("LIMIT" in read.upper() for read in reads), reads
    assert handoffs() == {
        w1: (awaiting, [worker]),
        w2: (awaiting, [worker]),
        o1: (awaiting, [other]),
        w3: done,
        o2: (pending, [other]),
        w4: (pending, []),
        o3: (pending, [other]),
    }
    assert store.set_notification_state(
        events[w4], awaiting, expected=NOTIFICATION_HANDOFF_PENDING
    )
    # Older handoffs settle on later replies, once the newer ones are answered.
    assert len(reply(other)) == 2
    assert handoffs() == {
        w1: (awaiting, [worker]),
        w2: (awaiting, [worker]),
        o1: done,
        w3: done,
        o2: (pending, []),
        w4: done,
        o3: (pending, []),
    }
    for event_id in (o2, o3):
        assert store.set_notification_state(
            events[event_id], awaiting, expected=NOTIFICATION_HANDOFF_PENDING
        )
    assert store.awaiting_worker(project, ticket.id, session_id=worker)
    assert len(reply(worker)) == 2
    assert list(handoffs().values()) == [done] * 7

    assert len(reply(worker)) == 2


def test_sessions_link_once_and_page_by_session_id(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket = _create(store, project, "Linked")
    sessions = sorted(uuid.uuid4().hex for _ in range(5))
    for index, session_id in enumerate(sessions):
        monkeypatch.setattr(
            "omnigent.factory.ticket_store.now_epoch", lambda value=100 + index // 2: value
        )
        linked = store.link_session(project, ticket.id, session_id)
        assert linked is not None and linked.involvement is None
    again = store.link_session(project, ticket.id, sessions[0], involvement="Wrote the fix")
    assert again is not None and again.involvement == "Wrote the fix"
    pages = _pages(lambda after: store.ticket_sessions(project, ticket.id, after=after, limit=2))
    assert [linked.session_id for page in pages for linked in page] == sessions
    newest = _pages(
        lambda after: store.ticket_sessions(
            project, ticket.id, after=after, limit=2, newest_first=True
        )
    )
    assert [linked.session_id for page in newest for linked in page] == list(reversed(sessions))
    assert store.linked_ticket_sessions(project, ticket.id, [sessions[0], "f" * 32]) == {
        sessions[0]
    }
    assert store.linked_ticket_sessions(project, ticket.id, []) == set()
    with pytest.raises(ValueError, match="Too many"):
        store.linked_ticket_sessions(project, ticket.id, [sessions[0]] * 101)
    assert store.unlink_session(project, ticket.id, sessions[1]) is True
    assert store.unlink_session(project, ticket.id, sessions[1]) is False
    assert store.link_session(project, uuid.uuid4().hex, sessions[0]) is None

    # Two threads link the same new session at once; both succeed and one link is stored.
    # SQLite runs one writer at a time, so only PostgreSQL can put both at the same point.
    if store._dialect == "postgresql":
        raced = uuid.uuid4().hex
        results = _link_from_two_threads(store, project, ticket.id, raced)
        assert len(results) == 2 and all(isinstance(result, TicketSession) for result in results)
        stored = [
            linked
            for page in _pages(
                lambda after: store.ticket_sessions(project, ticket.id, after=after)
            )
            for linked in page
            if linked.session_id == raced
        ]
        assert [linked.involvement for linked in stored] == ["Reviewed"]


def test_deletes_remove_activity_in_bounded_batches(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    monkeypatch.setattr(ticket_store, "DELETE_BATCH", 2)
    ticket = _create(store, project, "Busy")
    for _ in range(4):
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON)
    store.link_session(project, ticket.id, uuid.uuid4().hex)
    other = _create(store, project, "Other")

    # Writers that run after the sweeps add rows that only the locked final pass removes.
    # With a batch of two, the three events take that pass twice.
    sweep = store._delete_children
    swept: list[Any] = []

    def sweep_then_write(model: Any, order: Any, key: Any) -> None:
        sweep(model, order, key)
        swept.append(model)
        if len(swept) == len(ticket_store._CHILDREN):
            for _ in range(3):
                store.append_event(
                    project,
                    ticket.id,
                    kind="comment",
                    payload={},
                    actor=PERSON,
                    notification_state=NOTIFICATION_QUEUED,
                )
            store.link_session(project, ticket.id, uuid.uuid4().hex)

    monkeypatch.setattr(store, "_delete_children", sweep_then_write)
    assert store.delete_ticket(project, ticket.id) is True
    assert len(swept) == len(ticket_store._CHILDREN)
    assert store.get_ticket(project, ticket.id) is None
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    outbox = store.pending_notifications(tuple(NOTIFICATION_STATES)).items
    assert [event.ticket_id for event in outbox] == [other.id]
    # A writer that comes after the delete finds no ticket.
    assert store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON) is None
    assert store.link_session(project, ticket.id, uuid.uuid4().hex) is None
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    assert store.delete_ticket(project, ticket.id) is False
    assert store.get_ticket(project, other.id) is not None
    monkeypatch.setattr(store, "_delete_children", sweep)
    assert store.delete_project_tickets(project) == DeleteProgress(deleted=1, has_more=False)
    assert store.delete_project_tickets(project) == DeleteProgress(deleted=0, has_more=False)

    interrupted = _create(store, project, "Interrupted")
    for _ in range(4):
        store.append_event(project, interrupted.id, kind="comment", payload={}, actor=PERSON)
    store.link_session(project, interrupted.id, uuid.uuid4().hex)

    def sweep_then_fail(model: Any, order: Any, key: Any) -> None:
        sweep(model, order, key)
        raise RuntimeError("interrupted after the committed sweep")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_delete_children", sweep_then_fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            store.delete_project_tickets(project)
    assert store.get_ticket(project, interrupted.id) is not None
    assert store.list_events(project, interrupted.id).items == []
    assert store.delete_project_tickets(project) == DeleteProgress(deleted=1, has_more=False)
    assert store.ticket_sessions(project, interrupted.id).items == []
    assert store.pending_notifications(tuple(NOTIFICATION_STATES)).items == []

    for index in range(5):
        _create(store, project, f"Concurrent cleanup {index}")
    delete_ticket = store.delete_ticket
    candidates = store.list_tickets(project, limit=2).items
    raced_ids = {candidate.id for candidate in candidates}

    def another_deleter_wins(project_id: str, ticket_id: str) -> bool:
        if ticket_id in raced_ids:
            assert delete_ticket(project_id, ticket_id)
        return delete_ticket(project_id, ticket_id)

    with monkeypatch.context() as patch:
        patch.setattr(store, "delete_ticket", another_deleter_wins)
        progress = store.delete_project_tickets(project, max_tickets=2)
    assert progress == DeleteProgress(deleted=0, has_more=True)
    assert len(store.list_tickets(project).items) == 3
    deleted = 0
    while progress.has_more:
        progress = store.delete_project_tickets(project, max_tickets=2)
        deleted += progress.deleted
    assert deleted == 3
    assert store.list_tickets(project).items == []
    assert store.pending_notifications(tuple(NOTIFICATION_STATES)).items == []


def test_writes_racing_a_delete_leave_nothing_behind(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An append or link landing after the child batches is removed by the final pass."""
    ticket = _create(store, project, "Raced")
    batches = store._delete_children

    def then_write(model: Any, order: Any, key: Any) -> None:
        batches(model, order, key)
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON)
        store.link_session(project, ticket.id, uuid.uuid4().hex)

    monkeypatch.setattr(store, "_delete_children", then_write)
    assert store.delete_ticket(project, ticket.id) is True
    monkeypatch.undo()
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    # Once the ticket is gone, later writes find nothing to attach to.
    assert store.link_session(project, ticket.id, uuid.uuid4().hex) is None
    assert store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON) is None
    assert store.ticket_sessions(project, ticket.id).items == []


def test_every_listing_query_is_limited(store: SqlAlchemyProjectTicketStore, project: str) -> None:
    """Each read either names a full primary key or carries a LIMIT."""
    ticket = _create(store, project, "Bounded")
    with _statements(store) as statements:
        store.list_tickets(project, stage_id="open")
        store.list_events(project, ticket.id)
        store.latest_event(project, ticket.id, "created")
        store.ticket_sessions(project, ticket.id)
    with _statements(store) as outbox:
        store.pending_notifications((NOTIFICATION_PENDING, NOTIFICATION_QUEUED) * 10)
    selects = _selects(statements) + _selects(outbox)
    assert selects and all("LIMIT" in statement.upper() for statement in selects)


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield


def test_ticket_pages_and_multi_field_writes_use_one_cipher_batch(
    store: SqlAlchemyProjectTicketStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    created = [_create(store, project, f"Ticket {index}") for index in range(3)]
    assert cipher.calls == [("encrypt", 0, 5)] * 3
    cipher.calls.clear()
    page = store.list_tickets(project, limit=2)
    assert len(page.items) == 2 and page.next_cursor is not None
    assert cipher.calls == [("decrypt", 0, 12)]
    cipher.calls.clear()
    ticket = store.get_ticket(project, created[0].id)
    assert ticket is not None and ticket.title == "Ticket 0"
    assert cipher.calls == [("decrypt", 0, 4)]
    cipher.calls.clear()
    edited = store.update_ticket(
        project, ticket.id, actor=PERSON, title="Renamed", description="New text"
    )
    assert edited is not None and edited.title == "Renamed"
    assert cipher.calls == [("decrypt", 0, 4), ("encrypt", 0, 3)]
    persisted = store.get_ticket(project, ticket.id)
    assert persisted is not None
    assert (persisted.title, persisted.description) == ("Renamed", "New text")
    previous_events = store.list_events(project, ticket.id)
    cipher.failure = "encrypt"
    with pytest.raises(envelope.EnvelopeCipherUnavailableError):
        store.update_ticket(
            project, ticket.id, actor=PERSON, title="Not saved", description="Not saved"
        )
    cipher.failure = None
    assert store.get_ticket(project, ticket.id) == persisted
    assert store.list_events(project, ticket.id) == previous_events
    cipher.failure = "encrypt"
    with pytest.raises(envelope.EnvelopeCipherUnavailableError):
        _create(store, project, "Not committed")
    cipher.failure = None
    assert len(store.list_tickets(project).items) == 3
    cipher.calls.clear()
    events = store.list_events(project, ticket.id)
    assert len(events.items) == 2
    assert cipher.calls == [("decrypt", 0, 2)]
    for number in range(2):
        store.append_event(
            project, ticket.id, kind="output", payload={"file": number}, actor=PERSON
        )
    cipher.calls.clear()
    outputs = store.list_events_of_kind(project, ticket.id, "output", limit=1)
    assert [item.payload for item in outputs.items] == [{"file": 1}]
    assert outputs.next_cursor is not None
    assert cipher.calls == [("decrypt", 0, 2)]
    remaining = store.list_events_of_kind(
        project, ticket.id, "output", after=outputs.next_cursor, limit=1
    )
    assert [item.payload for item in remaining.items] == [{"file": 0}]
    cipher.damage = 0
    caplog.clear()
    with pytest.raises(envelope.EnvelopeDecodeError):
        store.list_tickets(project)
    assert "Unreadable stored content in project_tickets" in caplog.text
    assert all(value not in caplog.text for value in ("Renamed", "New text", "damaged item"))
    cipher.damage = None
    cipher.failure = "decrypt"
    with pytest.raises(envelope.EnvelopeCipherUnavailableError):
        store.list_tickets(project)


def test_project_cleanup_sees_children_committed_before_the_ticket_lock(
    store: SqlAlchemyProjectTicketStore, project: str, db_uri: str
) -> None:
    if store._engine.dialect.name == "sqlite":
        pytest.skip("SQLite serializes writers before candidate selection.")
    SqlAlchemyProjectStore(db_uri).create(project, "Cleanup", PERSON.user_id)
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
                    actor=PERSON,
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
    store: SqlAlchemyProjectTicketStore, project: str, db_uri: str
) -> None:
    SqlAlchemyProjectStore(db_uri).create(project, "Cleanup", PERSON.user_id)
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
    ticket_reads = [query for query in _selects(statements) if "FROM project_tickets" in query]
    candidates = ticket_reads[0]
    assert "ORDER BY project_tickets.id" in candidates and "LIMIT" in candidates
    assert "FOR UPDATE" not in candidates
    if store._engine.dialect.name != "sqlite":
        locks = [query for query in statements if "FOR UPDATE" in query]
        assert "FROM projects" in locks[0]
        ticket_locks = [query for query in locks if "FROM project_tickets" in query]
        assert len(ticket_locks) == 1
        assert "project_tickets.id =" in ticket_locks[0]
        assert "LIMIT" not in ticket_locks[0]
    assert store.get_ticket(project, tickets[1].id) == tickets[1]


@pytest.mark.parametrize("interrupted", [False, True])
def test_project_cleanup_bounds_rows_and_keeps_other_workspaces(
    store: SqlAlchemyProjectTicketStore,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    interrupted: bool,
) -> None:
    SqlAlchemyProjectStore(db_uri).create(project, "Cleanup", PERSON.user_id)
    ticket = _create(store, project, "Large history")
    with store._session("seed_large_history") as session:
        session.execute(
            sa.insert(SqlProjectTicketEvent),
            [
                {
                    "workspace_id": 0,
                    "project_id": project,
                    "ticket_id": ticket.id,
                    "id": uuid.uuid4().hex,
                    "position": index + 1,
                    "kind": 2,
                    "payload": {},
                    "created_at": 0,
                    "notification_state": 0,
                }
                for index in range(400)
            ],
        )
    store.link_session(project, ticket.id, uuid.uuid4().hex)
    with workspace_scope(8):
        SqlAlchemyProjectStore(db_uri).create(project, "Other workspace", PERSON.user_id)
        _create(store, project, "Retained")
    first = store.delete_project_ticket_batch(project)
    assert first == {"deleted": 0, "removed_rows": 200, "remaining": 1}
    if interrupted:
        events = _pages(lambda after: store.list_events(project, ticket.id, after=after))
        links = store.ticket_sessions(project, ticket.id)
        delete_children = ticket_store._delete_child_batch

        def delete_then_fail(*args: Any, **kwargs: Any) -> int:
            assert delete_children(*args, **kwargs) == 200
            raise RuntimeError("interrupted during the second batch")

        with monkeypatch.context() as patch:
            patch.setattr(ticket_store, "_delete_child_batch", delete_then_fail)
            with pytest.raises(RuntimeError, match="interrupted"):
                store.delete_project_ticket_batch(project)
        assert store.get_ticket(project, ticket.id) is not None
        assert _pages(lambda after: store.list_events(project, ticket.id, after=after)) == events
        assert store.ticket_sessions(project, ticket.id) == links
    second = store.delete_project_ticket_batch(project)
    assert second == {"deleted": 0, "removed_rows": 200, "remaining": 1}
    assert store.get_ticket(project, ticket.id) is not None
    third = store.delete_project_ticket_batch(project)
    assert third == {"deleted": 1, "removed_rows": 3, "remaining": 0}
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    assert store.delete_project_ticket_batch(project) == {
        "deleted": 0,
        "removed_rows": 0,
        "remaining": 0,
    }
    with workspace_scope(8):
        assert store.count_project_tickets(project) == 1


def test_cleanup_count_is_capped_before_aggregation(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    for index in range(3):
        _create(store, project, f"Ticket {index}")
    with _statements(store) as statements:
        assert store.count_project_tickets(project, limit=1) == 1
        assert store.count_project_tickets(project, limit=2) == 2
        assert store.count_project_tickets(project) == 3
    counts = [statement for statement in statements if statement.startswith("SELECT")]
    assert len(counts) == 3
    assert all("LIMIT" in statement.upper() for statement in counts)
    for invalid in (0, 5_001):
        with pytest.raises(ValueError, match="limit"):
            store.count_project_tickets(project, limit=invalid)


@pytest.mark.parametrize("boundary", ["empty", "oversized", "mixed-workspace"])
def test_notification_page_boundaries_do_not_query_or_decrypt(
    store: SqlAlchemyProjectTicketStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    from dataclasses import replace

    from omnigent.db import envelope
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    event = ticket_store.PendingNotification(
        workspace_id=0,
        project_id=project,
        ticket_id=uuid.uuid4().hex,
        id=uuid.uuid4().hex,
        position=0,
        kind="comment",
        actor=PERSON,
        created_at=0,
        notification_state=0,
    )
    with _statements(store) as statements:
        if boundary == "empty":
            assert store.notification_events([]) == {}
        elif boundary == "oversized":
            with pytest.raises(TicketStoreError):
                store.notification_events([event] * (ticket_store.OUTBOX_PAGE_MAX + 1))
        else:
            with pytest.raises(envelope.EnvelopeWorkspaceError):
                store.notification_events([event, replace(event, workspace_id=1)])
    assert statements == [] and cipher.calls == []


@pytest.mark.parametrize("payload", [None, b"invalid-envelope"])
def test_notification_page_isolates_damaged_payloads(
    store: SqlAlchemyProjectTicketStore,
    project: str,
    payload: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.db import envelope, envelope_rows
    from omnigent.db.db_models import PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES
    from omnigent.db.envelope import EnvelopeDecodeError, seal_envelopes
    from tests.db.test_envelope import _BatchCipher

    cipher = _BatchCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)

    ticket = _create(store, project, "Notification page")
    bad = store.append_event(
        project, ticket.id, kind="comment", payload={"text": "bad"}, actor=PERSON
    )
    good = store.append_event(
        project, ticket.id, kind="comment", payload={"text": "good"}, actor=PERSON
    )
    assert bad is not None and good is not None
    stored = (
        payload
        if isinstance(payload, bytes)
        else seal_envelopes(
            0,
            [payload],
            max_stored_bytes=PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES,
            domain="factory",
        )[0]
    )
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == 0,
                SqlProjectTicketEvent.project_id == project,
                SqlProjectTicketEvent.ticket_id == ticket.id,
                SqlProjectTicketEvent.id == bad.id,
            )
            .values(payload=sa.type_coerce(stored, sa.LargeBinary))
        )
    pending = store.pending_notifications([NOTIFICATION_PENDING]).items
    cipher.calls.clear()
    before = envelope_rows.UNREADABLE_ROWS[SqlProjectTicketEvent.__tablename__]
    opened = store.notification_events(pending)
    assert envelope_rows.UNREADABLE_ROWS[SqlProjectTicketEvent.__tablename__] == before + 1
    assert cipher.calls == [("decrypt", 0, len(pending) - int(isinstance(payload, bytes)))]
    assert isinstance(opened[bad.id], EnvelopeDecodeError)
    assert opened[good.id] == good
