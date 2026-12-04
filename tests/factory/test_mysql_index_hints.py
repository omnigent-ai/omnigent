"""Factory queries carry MySQL hints and sweep in primary-key order."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql, postgresql, sqlite

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc, SqlBetaFactoryEvent
from omnigent.factory import identity_store, project_settings, ticket_store
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore, day_of
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock

OWNER = "owner@example.test"
_HINT = re.compile(r"(?:FROM|UPDATE(?: /\*.*?\*/)*) (\w+)(?: AS (\w+))? FORCE INDEX \((\w+)\)")
_QUERY_NAME = re.compile(r"/\* queryName=([\w.]+) \*/")
_TICKET_NAMES = {
    "watch_ticket_activity": ticket_store.ACTIVITY_COUNTER_MAX_EXECUTION_MS,
    "select_ticket_notification_page": ticket_store.NOTIFICATION_PAGE_MAX_EXECUTION_MS,
    "select_linked_ticket_sessions": ticket_store.SESSION_LOOKUP_MAX_EXECUTION_MS,
    "update_ticket_notification_state": None,
    "delete_ticket_events": None,
    "delete_ticket_sessions": None,
}
_QUERY_LIMITS = {
    **{f"omnigent.factory.ticket_store.{name}": budget for name, budget in _TICKET_NAMES.items()},
    "omnigent.factory.identity_store.delete_project_identities": None,
    "omnigent.factory.project_settings.select_projects_with_lead": (
        project_settings.LEAD_LOOKUP_MAX_EXECUTION_MS
    ),
    **{
        f"omnigent.factory.beta.store.next_beta_factory_{table}_project": (
            beta_store.SWEEP_SEEK_MAX_EXECUTION_MS
        )
        for table in ("docs", "events")
    },
}


@contextmanager
def _query_hints(
    engine: sa.Engine, *, expected_names: set[str] | None = None
) -> Iterator[set[tuple[str, str]]]:
    found: set[tuple[str, str]] = set()
    named: set[str] = set()
    emitted: set[str] = set()

    def check(
        _connection: Any, _cursor: Any, statement: str, _parameters: Any, context: Any, _many: bool
    ) -> None:
        if context.compiled is None or not isinstance(
            context.compiled.statement, sa.sql.Select | sa.sql.Update | sa.sql.Delete
        ):
            return
        query = context.compiled.statement
        compiled = str(query.compile(dialect=mysql.dialect()))
        hints = {(table, index) for table, _alias, index in _HINT.findall(compiled)}
        found.update(hints)
        name = _QUERY_NAME.search(compiled)
        if name is not None:
            query_name = name[1]
            named.add(query_name)
            budget = _QUERY_LIMITS[query_name]
            if isinstance(query, sa.sql.Select):
                assert budget is not None and 0 < budget <= 1000
                assert compiled.startswith(f"SELECT /*+ MAX_EXECUTION_TIME({budget}) */")
            else:
                assert budget is None and "MAX_EXECUTION_TIME" not in compiled
            rendered = str(
                query.compile(dialect=mysql.dialect(), compile_kwargs={"render_postcompile": True})
            )
            if rendered not in emitted:
                print(f"FACTORY_MYSQL_SQL {query_name}\n{rendered}\nEND_FACTORY_MYSQL_SQL")
                emitted.add(rendered)
            if engine.dialect.name == "mysql":
                assert name[0] in statement
                assert ("MAX_EXECUTION_TIME" in statement) == (budget is not None)
        for dialect in (sqlite.dialect(), postgresql.dialect()):
            other = str(query.compile(dialect=dialect))
            assert "FORCE INDEX" not in other
            assert "queryName=" not in other
            if name is not None:
                assert "MAX_EXECUTION_TIME" not in other
        if engine.dialect.name == "mysql":
            assert hints == {(table, index) for table, _alias, index in _HINT.findall(statement)}

    sa.event.listen(engine, "before_cursor_execute", check)
    try:
        with recorded_statements(engines=[engine]) as statements:
            yield found
        assert statements
        if expected_names is not None:
            assert named == expected_names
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
    with _query_hints(
        store._engine,
        expected_names={f"omnigent.factory.ticket_store.{name}" for name in _TICKET_NAMES},
    ) as hints:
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
        assert store.set_notification_state(
            pending.items[0],
            ticket_store.NOTIFICATION_QUEUED,
            expected=ticket_store.NOTIFICATION_QUEUED,
        )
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
    with _query_hints(
        store._engine,
        expected_names={
            "omnigent.factory.identity_store.delete_project_identities",
            "omnigent.factory.project_settings.select_projects_with_lead",
        },
    ) as hints:
        assert SqlAlchemyFactorySettingsStore(db_uri).projects_turned_on(
            {project: {"factory": {"enabled": True}}}
        ) == {project}
        for index in range(2):
            store.create_identity(project, actor_user_id=OWNER, name=f"Role {index}")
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
    with _query_hints(
        store._engine,
        expected_names={
            "omnigent.factory.beta.store.next_beta_factory_docs_project",
            "omnigent.factory.beta.store.next_beta_factory_events_project",
        },
    ) as hints:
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


def test_sweep_project_seeks_use_the_full_primary_key_without_sorting(
    store: SqlAlchemyBetaFactoryStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    dialect = store._engine.dialect.name
    if dialect not in {"sqlite", "postgresql", "mysql"}:
        pytest.skip("SQLite, PostgreSQL and MySQL execution plans")
    tables = (SqlBetaFactoryDoc, SqlBetaFactoryEvent)
    with store._engine.begin() as connection:
        for model in tables:
            rows = []
            for index in range(1000):
                values: dict[str, Any] = {
                    "workspace_id": 0,
                    "project_id": f"{index:032x}",
                    "payload": {"v": 1},
                }
                if model is SqlBetaFactoryDoc:
                    values.update(kind=901, doc_key=b"k", updated_at=0)
                else:
                    values.update(stream=901, day=0, id=f"{index:032x}", created_at=0)
                rows.append(values)
            connection.execute(sa.insert(model), rows)
            if dialect != "sqlite":
                connection.exec_driver_sql(
                    f"ANALYZE TABLE {model.__tablename__}"
                    if dialect == "mysql"
                    else f"ANALYZE {model.__tablename__}"
                )
    plans: dict[str, list[str]] = {model.__tablename__: [] for model in tables}

    def explain(conn: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any) -> None:
        for model in tables:
            table = model.__tablename__
            if not sql.startswith("SELECT") or f"FROM {table}" not in sql:
                continue
            order = ", ".join(f"{table}.{col.name}" for col in model.__table__.primary_key)
            assert f"ORDER BY {order}" in sql
            cursor = conn.connection.cursor()
            try:
                cursor.execute(
                    ("EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN ") + sql,
                    parameters,
                )
                plan = "\n".join(str(tuple(row)) for row in cursor.fetchall())
            finally:
                cursor.close()
            plans[table].append(plan)
            assert not re.search(r"\bsort\b|filesort|temp b-tree", plan, re.IGNORECASE), plan
            if dialect == "sqlite":
                assert f"sqlite_autoindex_{table}_1" in plan, plan
            elif dialect == "postgresql":
                assert "Index" in plan and "pkey" in plan and "Seq Scan" not in plan, plan
            else:
                assert "PRIMARY" in plan, plan
            print(f"SWEEP_PLAN {dialect} {table}\n{plan}\nEND_SWEEP_PLAN")

    monkeypatch.setattr(beta_store, "SWEEP_PAGE_MAX", 2)
    sa.event.listen(store._engine, "before_cursor_execute", explain)
    try:
        with recorded_statements(engines=[store._engine]) as statements:
            for index in range(2):
                store.deleted_projects([index])
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", explain)
    assert statements
    assert all(len(found) == 2 for found in plans.values())


def test_event_continuations_seek_both_ranges_with_the_primary_key(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, record_property: Any
) -> None:
    dialect = store._engine.dialect.name
    if dialect not in {"sqlite", "postgresql", "mysql"}:
        pytest.skip("SQLite, PostgreSQL and MySQL execution plans")
    day = day_of(clock.now)
    store.append_events(project, "usage", [{"v": 1}])
    with store._engine.begin() as connection:
        template = dict(
            connection.execute(sa.select(SqlBetaFactoryEvent.__table__).limit(1)).mappings().one()
        )
        connection.execute(
            sa.insert(SqlBetaFactoryEvent.__table__),
            [
                dict(template, day=day + offset, id=f"{index:032x}")
                for offset in range(3)
                for index in range(1000)
            ],
        )
        connection.exec_driver_sql(
            "ANALYZE TABLE beta_factory_events"
            if dialect == "mysql"
            else "ANALYZE beta_factory_events"
        )
    plans: list[str] = []
    queries: list[str] = []

    def explain(conn: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any) -> None:
        if not sql.startswith("SELECT") or "FROM beta_factory_events" not in sql:
            return
        queries.append(sql)
        cursor = conn.connection.cursor()
        try:
            cursor.execute(
                ("EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN ") + sql, parameters
            )
            plan = "\n".join(str(tuple(row)) for row in cursor.fetchall())
        finally:
            cursor.close()
        plans.append(plan)
        assert not re.search(r"\bsort\b|filesort|temp b-tree", plan, re.IGNORECASE), plan
        if dialect == "sqlite":
            assert "SEARCH beta_factory_events USING INDEX" in plan, plan
            assert "workspace_id=?" in plan and "project_id=?" in plan and "stream=?" in plan, plan
            if len(plans) == 1:
                assert "day=?" in plan and "id>?" in plan, plan
            else:
                assert "sqlite_autoindex_beta_factory_events_1" in plan, plan
                assert "day>?" in plan and "day<?" in plan, plan
        elif dialect == "postgresql":
            assert "Index" in plan and "Seq Scan" not in plan and "Filter:" not in plan, plan
            assert "Index Cond:" in plan and "workspace_id =" in plan and "project_id =" in plan, (
                plan
            )
            assert "stream =" in plan, plan
            if len(plans) == 1:
                assert "id >" in plan and "day =" in plan, plan
            else:
                assert "day >=" in plan and "day <=" in plan, plan
        else:
            assert "PRIMARY" in plan, plan
            if len(plans) == 1:
                assert "'range'" in plan, plan
            else:
                # A one-day range can become an equality lookup on all four prefix keys.
                assert "'range'" in plan or (
                    "'ref'" in plan and "const,const,const,const" in plan
                ), plan
            assert "MAX_EXECUTION_TIME(1000)" in sql, sql

    sa.event.listen(store._engine, "before_cursor_execute", explain)
    try:
        with _query_hints(store._engine) as hints:
            page = store.read_events(
                project,
                "usage",
                first_day=day,
                last_day=day + 2,
                after=f"{day + 1}:{998:032x}",
                limit=2,
            )
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", explain)
    assert [(event.day, event.id) for event in page.items] == [
        (day + 1, f"{999:032x}"),
        (day + 2, f"{0:032x}"),
    ]
    assert page.next_cursor == f"{day + 2}:{0:032x}"
    assert hints == {("beta_factory_events", "PRIMARY")}
    assert len(queries) == 2, queries
    record_property("event_continuation_plans", "\n\n".join(plans))
    record_property("event_continuation_sql", "\n\n".join(queries))
    if dialect == "sqlite":
        deep_project = uuid.uuid4().hex
        vm_steps: dict[int, int] = {}
        vm_plans: dict[int, list[str]] = {}
        instructions: list[int] = []
        connections: set[Any] = set()
        reads: list[tuple[str, Any]] = []

        def capture(connection: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any) -> None:
            if sql.startswith("SELECT") and "FROM beta_factory_events" in sql:
                reads.append((sql, parameters))
                raw = connection.connection.driver_connection
                connections.add(raw)
                raw.set_progress_handler(lambda: instructions.append(1) or 0, 1)

        for earlier_rows in (1000, 10000):
            start = 0 if earlier_rows == 1000 else 1000
            rows = [
                dict(template, project_id=deep_project, day=day, id=f"{index:032x}")
                for index in range(start, earlier_rows)
            ]
            if start == 0:
                rows.extend(
                    dict(template, project_id=deep_project, day=day + 1, id=f"{index:032x}")
                    for index in range(3)
                )
            with store._engine.begin() as connection:
                connection.execute(sa.insert(SqlBetaFactoryEvent.__table__), rows)
                connection.exec_driver_sql("ANALYZE beta_factory_events")
            instructions.clear()
            connections.clear()
            reads.clear()

            sa.event.listen(store._engine, "before_cursor_execute", capture)
            try:
                page = store.read_events(
                    deep_project,
                    "usage",
                    first_day=day,
                    last_day=day + 1,
                    after=f"{day + 1}:" + "0" * 32,
                    limit=1,
                )
                assert [event.id for event in page.items] == [f"{1:032x}"]
                assert page.next_cursor == f"{day + 1}:{1:032x}"
                assert instructions, "Measure the connection the store actually uses"
                vm_steps[earlier_rows] = len(instructions)
            finally:
                sa.event.remove(store._engine, "before_cursor_execute", capture)
                for raw in connections:
                    raw.set_progress_handler(None, 0)
            with store._engine.connect() as connection:
                vm_plans[earlier_rows] = [
                    str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args).all())
                    for sql, args in reads
                ]
        record_property("continuation_vm_steps", str(vm_steps))
        record_property("continuation_plans", str(vm_plans))
        assert max(vm_steps.values()) < 1000, (vm_steps, vm_plans)
        assert vm_steps[10000] <= vm_steps[1000] * 2 + 100, (vm_steps, vm_plans)
