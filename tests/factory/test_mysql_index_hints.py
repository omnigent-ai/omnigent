"""Factory range reads pin their MySQL indexes without changing other dialects."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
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


@contextmanager
def _query_hints(engine: sa.Engine) -> Iterator[set[tuple[str, str]]]:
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
            yield found
        assert statements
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
    with _query_hints(store._engine) as hints:
        for stage in (None, "open"):
            first = store.list_tickets(project, stage_id=stage, limit=1)
            assert first.next_cursor is not None
            store.list_tickets(project, stage_id=stage, after=first.next_cursor, limit=1)
        store.list_tickets_with_roles(project)
        store.get_ticket_with_context(project, ticket.id)
        store.newest_positions(project, [item.id for item in tickets])
        assert store.stage_counts(project, ["open"], cap=5) == {"open": 2}
        for reverse in (False, True):
            first = store.list_events(project, ticket.id, limit=1, newest_first=reverse)
            assert first.next_cursor is not None
            store.list_events(
                project, ticket.id, after=first.next_cursor, limit=1, newest_first=reverse
            )
            links = store.ticket_sessions(project, ticket.id, limit=1, newest_first=reverse)
            assert links.next_cursor is not None
            store.ticket_sessions(
                project, ticket.id, after=links.next_cursor, limit=1, newest_first=reverse
            )
        links = store.ticket_sessions(project, ticket.id).items
        store.linked_ticket_sessions(project, ticket.id, [link.session_id for link in links])
        store.latest_event(project, ticket.id, "created")
        store.recent_events(project, ticket.id, "created", before=100)
        pending = store.pending_notifications((ticket_store.NOTIFICATION_PENDING,))
        store.notification_events(pending.items)
        assert pending.items
        store.set_notification_state(pending.items[0], ticket_store.NOTIFICATION_QUEUED)
        store.awaiting_worker(project, ticket.id)
        with store._session("test_lock_stage") as session:
            ticket_store.lock_stage_tickets(session, project, "open", limit=5)
        assert store.count_project_tickets(project) == 2
        assert store.delete_project_ticket_batch(project)["deleted"] == 2
    assert hints == {
        ("project_tickets", "PRIMARY"),
        ("project_tickets", "ix_project_tickets_created"),
        ("project_tickets", "ix_project_tickets_stage"),
        ("project_ticket_events", "PRIMARY"),
        ("project_ticket_events", "ix_project_ticket_events_position"),
        ("project_ticket_events", "ix_project_ticket_events_kind"),
        ("project_ticket_events", "ix_project_ticket_events_notification"),
        ("project_ticket_sessions", "PRIMARY"),
        ("project_ticket_sessions", "ix_project_ticket_sessions_created"),
        ("project_identities", "PRIMARY"),
    }


def test_identity_queries_pin_indexes_and_order_the_delete_batch(db_uri: str) -> None:
    project = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project, "Board", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    store = SqlAlchemyProjectIdentityStore(db_uri)
    with _query_hints(store._engine) as hints:
        assert SqlAlchemyFactorySettingsStore(db_uri).projects_turned_on(
            {project: {"factory": {"enabled": True}}}
        ) == {project}
        for index in range(2):
            store.create_identity(project, actor_user_id=OWNER, name=f"Role {index}")
        with recorded_statements(engines=[store._engine]) as name_queries:
            with store._session("test_other_names") as session:
                assert store._other_names(session, project, exclude_id=None) == {
                    "role 0",
                    "role 1",
                }
        name_queries = [query for query in name_queries if query.startswith("SELECT")]
        assert len(name_queries) == 1
        assert "!=" not in name_queries[0] and "<>" not in name_queries[0]
        if store._engine.dialect.name == "mysql":
            print(f"Recorded MySQL identity-name query: {name_queries[0]}")
        first = store.list_identities(project, limit=1)
        assert first.next_cursor is not None
        store.list_identities(project, after=first.next_cursor, limit=1)
        with store._session("test_identity_ids") as session:
            assert identity_store.identity_ids(session, project)
        with recorded_statements(engines=[store._engine]) as statements:
            assert store.delete_project_identities(project) == 3
    batches = [sql for sql in statements if sql.startswith("SELECT")]
    assert batches and all("ORDER BY project_identities.id" in sql for sql in batches)
    assert hints == {
        ("project_identities", "PRIMARY"),
        ("project_identities", "ix_project_identities_created"),
    }


def test_beta_queries_pin_indexes(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, _beta_registry: None
) -> None:
    with _query_hints(store._engine) as hints:
        for key in ("a", "b"):
            store.put_doc(project, "seen", key, {"v": 1, "n": 0})
        first = store.list_docs(project, "seen", limit=1)
        assert first.next_cursor is not None
        store.list_docs(project, "seen", after=first.next_cursor, limit=1)
        store.add_to_totals(project, "seen", {"a": 1, "b": 1}, field="n")
        store.append_events(project, "usage", [{"v": 1}, {"v": 1}])
        day = day_of(clock.now)
        events = store.read_events(project, "usage", first_day=day, last_day=day, limit=1)
        assert events.next_cursor is not None
        store.read_events(
            project, "usage", first_day=day, last_day=day, after=events.next_cursor, limit=1
        )
        store.enqueue("jobs", project, {"v": 1})
        assert store.claim("jobs")
        store.deleted_projects()
        store.sweep_queue({})
        while store.delete_project(project):
            pass
        clock.now += 100 * 86400
        for step in store.purge_steps():
            step()
    assert hints == {
        ("beta_factory_docs", "PRIMARY"),
        ("beta_factory_docs", "ix_beta_factory_docs_expiry"),
        ("beta_factory_events", "PRIMARY"),
        ("beta_factory_events", "ix_beta_factory_events_purge"),
        ("beta_factory_events", "ix_beta_factory_events_purge_by_stream"),
        ("beta_factory_queue", "PRIMARY"),
        ("beta_factory_queue", "ix_beta_factory_queue_due"),
    }
