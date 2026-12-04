"""Factory range reads pin their MySQL indexes without changing other dialects."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from functools import partial
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import mysql, postgresql, sqlite

from omnigent.factory import identity_store, ticket_store
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore, day_of
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock

OWNER = "owner@example.test"
_HINT = re.compile(r"(?:FROM|UPDATE) (\w+)(?: AS (\w+))? FORCE INDEX \((\w+)\)")


def _query_hints(
    engine: sa.Engine, operation: Callable[[], Any], expected: set[tuple[str, str]]
) -> Any:
    found: set[tuple[str, str]] = set()

    def check(
        _connection: Any, _cursor: Any, statement: str, _parameters: Any, context: Any, _many: bool
    ) -> None:
        if context.compiled is None or not isinstance(
            context.compiled.statement, sa.sql.Select | sa.sql.Update
        ):
            return
        query = context.compiled.statement
        compiled = str(query.compile(dialect=mysql.dialect()))
        hints = {(table, index) for table, _alias, index in _HINT.findall(compiled)}
        found.update(hints)
        for dialect in (sqlite.dialect(), postgresql.dialect()):
            assert "FORCE INDEX" not in str(query.compile(dialect=dialect))
        if engine.dialect.name == "mysql":
            assert hints == {(table, index) for table, _alias, index in _HINT.findall(statement)}

    sa.event.listen(engine, "before_cursor_execute", check)
    try:
        with recorded_statements(engines=[engine]) as statements:
            result = operation()
        assert statements
        assert found == expected
        return result
    finally:
        sa.event.remove(engine, "before_cursor_execute", check)


def test_ticket_queries_pin_their_range_and_batch_indexes(db_uri: str) -> None:
    project = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project, "Board", OWNER)
    store = SqlAlchemyProjectTicketStore(db_uri)
    actor = EventActor(user_id=OWNER)
    tickets = [
        store.create_ticket(
            project, title=f"Ticket {index}", description="", stage_id="open", actor=actor
        )
        for index in range(2)
    ]
    ticket = tickets[0]
    store.append_event(project, ticket.id, kind="comment", payload={}, actor=actor)
    for _ in range(2):
        store.link_session(project, ticket.id, uuid.uuid4().hex)
    query = partial(_query_hints, store._engine)
    primary = {("project_tickets", "PRIMARY")}
    created = {("project_tickets", "ix_project_tickets_created")}
    stage_index = {("project_tickets", "ix_project_tickets_stage")}
    identities = {("project_identities", "PRIMARY")}
    event_position = {("project_ticket_events", "ix_project_ticket_events_position")}
    event_kind = {("project_ticket_events", "ix_project_ticket_events_kind")}
    notifications = {("project_ticket_events", "ix_project_ticket_events_notification")}
    session_created = {("project_ticket_sessions", "ix_project_ticket_sessions_created")}
    session_primary = {("project_ticket_sessions", "PRIMARY")}
    for stage in (None, "open"):
        expected = created if stage is None else stage_index
        first = query(partial(store.list_tickets, project, stage_id=stage, limit=1), expected)
        assert first.next_cursor is not None
        query(
            partial(store.list_tickets, project, stage_id=stage, after=first.next_cursor, limit=1),
            expected,
        )
    query(partial(store.list_tickets_with_roles, project), created | identities)
    query(partial(store.get_ticket_with_context, project, ticket.id), identities | event_kind)
    query(partial(store.newest_positions, project, [item.id for item in tickets]), primary)
    assert query(partial(store.stage_counts, project, ["open"], cap=5), stage_index) == {"open": 2}
    for reverse in (False, True):
        first = query(
            partial(store.list_events, project, ticket.id, limit=1, newest_first=reverse),
            event_position,
        )
        assert first.next_cursor is not None
        query(
            partial(
                store.list_events,
                project,
                ticket.id,
                after=first.next_cursor,
                limit=1,
                newest_first=reverse,
            ),
            event_position,
        )
        sessions_index = session_created if reverse else session_primary
        links = query(
            partial(store.ticket_sessions, project, ticket.id, limit=1, newest_first=reverse),
            sessions_index,
        )
        assert links.next_cursor is not None
        query(
            partial(
                store.ticket_sessions,
                project,
                ticket.id,
                after=links.next_cursor,
                limit=1,
                newest_first=reverse,
            ),
            sessions_index,
        )
    links = query(partial(store.ticket_sessions, project, ticket.id), session_primary).items
    query(
        partial(
            store.linked_ticket_sessions, project, ticket.id, [link.session_id for link in links]
        ),
        session_primary,
    )
    query(partial(store.latest_event, project, ticket.id, "created"), event_kind)
    query(partial(store.recent_events, project, ticket.id, "created", before=100), event_kind)
    pending = query(
        partial(store.pending_notifications, (ticket_store.NOTIFICATION_PENDING,)), notifications
    )
    query(
        partial(store.notification_events, pending.items), {("project_ticket_events", "PRIMARY")}
    )
    assert pending.items
    query(
        partial(store.set_notification_state, pending.items[0], ticket_store.NOTIFICATION_QUEUED),
        {("project_ticket_events", "PRIMARY")},
    )
    query(partial(store.awaiting_worker, project, ticket.id), notifications)
    with store._session("test_lock_stage") as session:
        query(
            partial(ticket_store.lock_stage_tickets, session, project, "open", limit=5),
            stage_index,
        )
    assert query(partial(store.count_project_tickets, project), primary) == 2
    assert (
        query(
            partial(store.delete_project_ticket_batch, project),
            primary | session_primary | {("project_ticket_events", "PRIMARY")},
        )["deleted"]
        == 2
    )


def test_identity_queries_pin_indexes_and_order_the_delete_batch(db_uri: str) -> None:
    project = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project, "Board", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    store = SqlAlchemyProjectIdentityStore(db_uri)
    query = partial(_query_hints, store._engine)
    primary = {("project_identities", "PRIMARY")}
    created = {("project_identities", "ix_project_identities_created")}
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    assert query(
        partial(settings.projects_turned_on, {project: {"factory": {"enabled": True}}}), primary
    ) == {project}
    for index in range(2):
        query(
            partial(store.create_identity, project, actor_user_id=OWNER, name=f"Role {index}"),
            primary,
        )
    first = query(partial(store.list_identities, project, limit=1), created)
    assert first.next_cursor is not None
    query(partial(store.list_identities, project, after=first.next_cursor, limit=1), created)
    with store._session("test_identity_ids") as session:
        assert query(partial(identity_store.identity_ids, session, project), created)
    with recorded_statements(engines=[store._engine]) as statements:
        assert query(partial(store.delete_project_identities, project), primary) == 3
    batches = [sql for sql in statements if sql.startswith("SELECT")]
    assert batches and all("ORDER BY project_identities.id" in sql for sql in batches)


def test_beta_queries_pin_indexes(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, _beta_registry: None
) -> None:
    query = partial(_query_hints, store._engine)
    docs = {("beta_factory_docs", "PRIMARY")}
    events_index = {("beta_factory_events", "PRIMARY")}
    queue_primary = {("beta_factory_queue", "PRIMARY")}
    queue_due = {("beta_factory_queue", "ix_beta_factory_queue_due")}
    for key in ("a", "b"):
        query(partial(store.put_doc, project, "seen", key, {"v": 1, "n": 0}), set())
    first = query(partial(store.list_docs, project, "seen", limit=1), docs)
    assert first.next_cursor is not None
    query(partial(store.list_docs, project, "seen", after=first.next_cursor, limit=1), docs)
    query(partial(store.add_to_totals, project, "seen", {"a": 1, "b": 1}, field="n"), docs)
    query(partial(store.append_events, project, "usage", [{"v": 1}, {"v": 1}]), set())
    day = day_of(clock.now)
    events = query(
        partial(store.read_events, project, "usage", first_day=day, last_day=day, limit=1),
        events_index,
    )
    assert events.next_cursor is not None
    query(
        partial(
            store.read_events,
            project,
            "usage",
            first_day=day,
            last_day=day,
            after=events.next_cursor,
            limit=1,
        ),
        events_index,
    )
    query(partial(store.enqueue, "jobs", project, {"v": 1}), set())
    assert query(partial(store.claim, "jobs"), queue_due | queue_primary)
    query(store.deleted_projects, docs | events_index)
    query(partial(store.sweep_queue, {}), queue_primary)
    assert query(partial(store.delete_project, project), events_index) > 0
    assert query(partial(store.delete_project, project), events_index | docs) > 0
    assert query(partial(store.delete_project, project), events_index | docs) == 0
    clock.now += 100 * 86400
    steps = store.purge_steps()
    query(steps[0], docs | {("beta_factory_docs", "ix_beta_factory_docs_expiry")})
    for step in steps[1:-2]:
        query(step, {("beta_factory_events", "ix_beta_factory_events_purge_by_stream")})
    query(steps[-2], {("beta_factory_events", "ix_beta_factory_events_purge")})
    query(steps[-1], queue_due)
