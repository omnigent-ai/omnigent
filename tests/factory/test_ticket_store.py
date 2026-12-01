"""The Factory ticket store: bounded, keyset-paged tickets, activity and linked sessions."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import workspace_scope
from omnigent.factory import ticket_store
from omnigent.factory.ticket_store import (
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    NOTIFICATION_SKIPPED,
    EventActor,
    SqlAlchemyProjectTicketStore,
    TicketChange,
    TicketEventCapError,
    TicketStoreError,
    TicketValueTooLargeError,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

PERSON = EventActor(user_id="owner@example.com")
AGENT = EventActor(session_id=uuid.uuid4().hex, agent_id=uuid.uuid4().hex)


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


def _pages(fetch: Any) -> list[list[Any]]:
    pages, cursor = [], None
    while True:
        page = fetch(cursor)
        pages.append(page.items)
        if page.next_cursor is None:
            return pages
        cursor = page.next_cursor


def test_a_new_ticket_starts_with_its_created_event(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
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
    unchanged = store.edit_ticket(
        project, ticket.id, actor=PERSON, edit=lambda *_: TicketChange(title="Edited")
    )
    assert unchanged == (edited, [])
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


def test_events_take_consecutive_positions_and_count_comments(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Chatty")
    for index in range(5):
        event = store.append_event(
            project,
            ticket.id,
            kind="comment" if index % 2 == 0 else "execution",
            payload={"text": f"note {index}"},
            actor=PERSON,
            latest_update=f"note {index}",
        )
        assert event is not None and event.position == index + 1
    current = store.get_ticket(project, ticket.id)
    assert current is not None and (current.comment_count, current.latest_update) == (3, "note 4")
    pages = _pages(lambda after: store.list_events(project, ticket.id, after=after, limit=2))
    assert [event.position for page in pages for event in page] == list(range(6))
    latest = store.latest_event(project, ticket.id, "comment")
    assert latest is not None and latest.payload == {"text": "note 4"}
    with pytest.raises(TicketStoreError):
        store.append_event(project, ticket.id, kind="nonsense", payload={}, actor=PERSON)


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
    ticket = _create(store, project, "Small")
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
    store: SqlAlchemyProjectTicketStore,
) -> None:
    events = []
    for workspace in (2, 1):
        with workspace_scope(workspace):
            project = uuid.uuid4().hex
            ticket = _create(store, project, f"w{workspace}")
            events.append(store.list_events(project, ticket.id).items[0])
            queued = store.append_event(
                project,
                ticket.id,
                kind="comment",
                payload={},
                actor=PERSON,
                notification_state=NOTIFICATION_QUEUED,
            )
            assert queued is not None
            events.append(queued)
            store.append_event(
                project,
                ticket.id,
                kind="comment",
                payload={},
                actor=PERSON,
                notification_state=NOTIFICATION_SKIPPED,
            )
    wanted = (NOTIFICATION_PENDING, NOTIFICATION_QUEUED)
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
    assert [len(page) for page in pages] == [3, 1]
    assert [event.id for page in pages for event in page] == [event.id for event in expected]

    first = expected[0]
    assert store.set_notification_state(
        first, NOTIFICATION_SKIPPED, expected=NOTIFICATION_QUEUED
    ) is (first.notification_state == NOTIFICATION_QUEUED)
    assert store.set_notification_state(first, NOTIFICATION_SKIPPED) is True
    remaining = store.pending_notifications(wanted).items
    assert first.id not in {event.id for event in remaining} and len(remaining) == 3


def test_sessions_link_once_and_page_by_session_id(
    store: SqlAlchemyProjectTicketStore, project: str
) -> None:
    ticket = _create(store, project, "Linked")
    sessions = sorted(uuid.uuid4().hex for _ in range(5))
    for session_id in sessions:
        linked = store.link_session(project, ticket.id, session_id)
        assert linked is not None and linked.involvement is None
    again = store.link_session(project, ticket.id, sessions[0], involvement="Wrote the fix")
    assert again is not None and again.involvement == "Wrote the fix"
    pages = _pages(lambda after: store.ticket_sessions(project, ticket.id, after=after, limit=2))
    assert [linked.session_id for page in pages for linked in page] == sessions
    assert store.unlink_session(project, ticket.id, sessions[1]) is True
    assert store.unlink_session(project, ticket.id, sessions[1]) is False
    assert store.link_session(project, uuid.uuid4().hex, sessions[0]) is None


def test_deletes_remove_activity_in_bounded_batches(
    store: SqlAlchemyProjectTicketStore, project: str, monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    monkeypatch.setattr(ticket_store, "DELETE_BATCH", 2)
    ticket = _create(store, project, "Busy")
    for _ in range(4):
        store.append_event(project, ticket.id, kind="comment", payload={}, actor=PERSON)
    store.link_session(project, ticket.id, uuid.uuid4().hex)
    other = _create(store, project, "Other")

    assert store.delete_ticket(project, ticket.id) is True
    assert store.get_ticket(project, ticket.id) is None
    assert store.list_events(project, ticket.id).items == []
    assert store.ticket_sessions(project, ticket.id).items == []
    assert store.delete_ticket(project, ticket.id) is False
    assert store.get_ticket(project, other.id) is not None
    assert store.delete_project_tickets(project) == 1
    assert store.delete_project_tickets(project) == 0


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
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    engine = store._engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        store.list_tickets(project, stage_id="open")
        store.list_events(project, ticket.id)
        store.latest_event(project, ticket.id, "created")
        store.ticket_sessions(project, ticket.id)
        store.pending_notifications((NOTIFICATION_PENDING, NOTIFICATION_QUEUED))
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert statements and all("LIMIT" in statement.upper() for statement in statements)


@pytest.fixture(autouse=True)
def _default_workspace() -> Iterator[None]:
    with workspace_scope(0):
        yield
