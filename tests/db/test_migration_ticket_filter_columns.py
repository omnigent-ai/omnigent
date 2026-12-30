"""Ticket filter DDL is additive and retry-safe; owner reads require its columns."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command, op
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.orm import Session, undefer

from omnigent.db.db_models import (
    SqlProject,
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlProjectTicketSession,
    workspace_scope,
)
from omnigent.db.utils import _build_alembic_config
from omnigent.factory import ticket_store
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore

_PREVIOUS = "e65ac7910b42"
_REVISION = "7a1d9c4e82b6"
_COLUMNS = ("owner_id", "assignee_id", "kind")
_CONFIGURED_DIALECT = sa.engine.make_url(
    os.environ.get("OMNIGENT_TEST_DB_URI") or "sqlite://"
).get_backend_name()
_INDEXES = {
    f"ix_project_tickets_{suffix}": [
        "workspace_id",
        "project_id",
        column,
        "stage_id",
        "created_at",
        "id",
    ]
    for suffix, column in zip(("owner", "assignee", "kind"), _COLUMNS, strict=True)
}


def _migrate(engine: sa.Engine, step: str, target: str) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as conn:
        if engine.dialect.name == "cockroachdb":
            conn.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        config.attributes["connection"] = conn
        getattr(command, step)(config, target)
        conn.commit()


@pytest.fixture
def previous_revision_engine(tmp_path: Path) -> Iterator[sa.Engine]:
    """Use a private database; never rewind the shared worker database."""
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
    admin = sa.create_engine(root_uri, isolation_level="AUTOCOMMIT") if root_uri else None
    name = f"ticket_filters_{uuid4().hex}"
    uri = f"sqlite:///{tmp_path / 'tickets.db'}"
    engine = None
    try:
        if admin is not None:
            with admin.connect() as conn:
                conn.execute(sa.text(f"CREATE DATABASE {name}"))
            uri = admin.url.set(database=name).render_as_string(hide_password=False)
        engine = sa.create_engine(uri)
        if engine.dialect.name == "cockroachdb":
            # CockroachDB starts from metadata in production. Reconstruct the old
            # ticket schema and stamp it, then run the actual revision under test.
            metadata = sa.MetaData()
            table = SqlProjectTicket.__table__.to_metadata(metadata)
            for index in list(table.indexes):
                if index.name in _INDEXES or index.name == "ix_project_tickets_ask_open":
                    table.indexes.remove(index)
            for column in (*_COLUMNS, "ask_open_at"):
                table._columns.remove(table.c[column])
            # Table copies lose the SQLite-only guards on these value checks.
            # CockroachDB's old schema has none of these constraints.
            for copied_table in metadata.tables.values():
                for constraint in list(copied_table.constraints):
                    if isinstance(constraint, sa.CheckConstraint):
                        copied_table.constraints.remove(constraint)
            with engine.connect() as conn:
                conn.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
                metadata.create_all(conn)
                conn.commit()
            _migrate(engine, "stamp", _PREVIOUS)
        else:
            _migrate(engine, "upgrade", _PREVIOUS)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if admin is not None:
            with admin.connect() as conn:
                cascade = " CASCADE" if admin.dialect.name == "cockroachdb" else ""
                conn.execute(sa.text(f"DROP DATABASE IF EXISTS {name}{cascade}"))
            admin.dispose()


@pytest.fixture
def postgres_revision_engine(request: pytest.FixtureRequest) -> sa.Engine:
    # Request the database dynamically so other dialects skip before setup or locking.
    if _CONFIGURED_DIALECT != "postgresql":
        pytest.skip("requires PostgreSQL")
    return request.getfixturevalue("previous_revision_engine")


@pytest.fixture
def ticket_store_engine(previous_revision_engine: sa.Engine) -> sa.Engine:
    engine = previous_revision_engine
    if engine.dialect.name == "cockroachdb":
        # Only store tests need these tables; the migration changes project_tickets alone.
        metadata = sa.MetaData()
        for model in (SqlProject, SqlProjectTicketEvent, SqlProjectTicketSession):
            table = model.__table__.to_metadata(metadata)
            for constraint in list(table.constraints):
                if isinstance(constraint, sa.CheckConstraint):
                    table.constraints.remove(constraint)
        with engine.connect() as conn:
            conn.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            metadata.create_all(conn)
            conn.commit()
    else:
        # The store reads priority, which a later revision adds; CockroachDB's
        # metadata-built table already has it.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "ALTER TABLE project_tickets ADD COLUMN priority SMALLINT DEFAULT 0 NOT NULL"
                )
            )
    return engine


def _assert_schema(engine: sa.Engine) -> None:
    inspector = sa.inspect(engine)
    columns = {column["name"]: column for column in inspector.get_columns("project_tickets")}
    for name in _COLUMNS:
        assert columns[name]["nullable"] is True
        assert columns[name]["default"] is None
    assert columns["owner_id"]["type"].length == 256
    assert columns["kind"]["type"].length == 64
    if engine.dialect.name == "mysql":
        assert str(columns["assignee_id"]["type"]) == "BINARY(16)"
    indexes = {index["name"]: index for index in inspector.get_indexes("project_tickets")}
    for name, expected in _INDEXES.items():
        assert indexes[name]["column_names"] == expected
        assert not indexes[name]["unique"]
    with engine.connect() as conn:
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _REVISION
        )


def _checks_and_indexes(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    return {
        "checks": {
            check["name"]: " ".join(check["sqltext"].split())
            for check in inspector.get_check_constraints("project_tickets")
        },
        "indexes": {
            index["name"]: (tuple(index["column_names"]), bool(index["unique"]))
            for index in inspector.get_indexes("project_tickets")
        },
    }


def _store(engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> SqlAlchemyProjectTicketStore:
    monkeypatch.setattr(ticket_store, "get_or_create_engine", lambda _: engine)
    return SqlAlchemyProjectTicketStore(
        engine.url.render_as_string(hide_password=False),
        ticket_numbers_ready=lambda: False,
    )


def _insert_legacy_ticket(engine: sa.Engine, project: str) -> str:
    """Seed a pre-projection row without invoking a writer that requires the new DDL."""
    ticket_id = uuid4().hex
    with engine.begin() as conn:
        conn.execute(
            SqlProject.__table__.insert().values(
                workspace_id=0,
                id=project,
                name="Legacy project",
                user_id="owner@example.com",
                created_at=1,
                updated_at=1,
                config=None,
            )
        )
        conn.execute(
            SqlProjectTicket.__table__.insert().values(
                workspace_id=0,
                project_id=project,
                id=ticket_id,
                title="Keep this ticket",
                description="Details",
                stage_id="open",
                tags=[],
                related_ids=None,
                latest_update="",
                requested_by=None,
                comment_count=0,
                next_event_position=0,
                created_at=1,
                updated_at=1,
            )
        )
    return ticket_id


def test_upgrade_preserves_rows_and_downgrade_can_upgrade_again(
    ticket_store_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ticket_store_engine
    store = _store(engine, monkeypatch)
    project = uuid4().hex
    actor = EventActor(user_id="owner@example.com")
    ticket_id = _insert_legacy_ticket(engine, project)
    before = {c["name"] for c in sa.inspect(engine).get_columns("project_tickets")}
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    assert {c["name"] for c in sa.inspect(engine).get_columns("project_tickets")} == before | set(
        _COLUMNS
    )
    with engine.connect() as conn:
        assert tuple(
            conn.execute(sa.text("SELECT owner_id, assignee_id, kind FROM project_tickets")).one()
        ) == (None, None, None)
    with workspace_scope(0), Session(engine) as session:
        row = session.get(SqlProjectTicket, (0, project, ticket_id))
        assert row is not None
        row.owner_id, row.assignee_id, row.kind = "owner@example.com", uuid4().hex, "task"
        session.commit()
    with workspace_scope(0):
        ticket = store.get_ticket(project, ticket_id)
        assert ticket is not None and ticket.owner_id == "owner@example.com"
    populated = _ticket_schema_and_rows(engine)
    _migrate(engine, "downgrade", _PREVIOUS)
    assert _ticket_schema_and_rows(engine) == populated
    with workspace_scope(0):
        assert store.get_ticket(project, ticket.id) == ticket
        updated = store.update_ticket(project, ticket.id, title="After rollback", actor=actor)
        assert updated is not None and updated.title == "After rollback"
        created = store.create_ticket(
            project, title="Created after rollback", description="", stage_id="open", actor=actor
        )
        assert store.get_ticket(project, created.id) == created
    after_crud = _ticket_schema_and_rows(engine)
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    assert _ticket_schema_and_rows(engine) == after_crud


@pytest.mark.parametrize(
    "failure_after",
    [pytest.param(None, id="successive_retries")]
    if _CONFIGURED_DIALECT == "cockroachdb"
    else range(1, 7),
)
def test_upgrade_retries_after_each_step(
    previous_revision_engine: sa.Engine,
    monkeypatch: pytest.MonkeyPatch,
    failure_after: int | None,
) -> None:
    engine = previous_revision_engine
    failures = range(1, 7) if failure_after is None else [failure_after]
    for step in failures:
        calls = 0
        # Each CockroachDB attempt resumes after the previous committed step.
        interrupt_at = 2 if failure_after is None else step + 1

        def after_step(original: Any, interrupt_at: int = interrupt_at) -> Any:
            def invoke(*args: Any, **kwargs: Any) -> Any:
                nonlocal calls
                # Fail before the next step, after any preceding DDL has committed.
                calls += 1
                if calls == interrupt_at:
                    raise RuntimeError("injected interruption")
                return original(*args, **kwargs)

            return invoke

        with monkeypatch.context() as patch:
            patch.setattr(op, "execute", after_step(op.execute))
            patch.setattr(op, "add_column", after_step(op.add_column))
            patch.setattr(op, "create_index", after_step(op.create_index))
            patch.setattr(
                HeadMaintainer, "update_to_step", after_step(HeadMaintainer.update_to_step)
            )
            with pytest.raises(RuntimeError, match="injected interruption"):
                _migrate(engine, "upgrade", _REVISION)
        if failure_after is None:
            assert calls == 2
            inspector = sa.inspect(engine)
            columns = {column["name"] for column in inspector.get_columns("project_tickets")}
            indexes = {index["name"] for index in inspector.get_indexes("project_tickets")}
            assert columns & set(_COLUMNS) == set(_COLUMNS[:step])
            assert indexes & set(_INDEXES) == set(list(_INDEXES)[: max(0, step - 3)])
            with engine.connect() as conn:
                assert (
                    conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
                    == _PREVIOUS
                )
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_lost_stamp_runs_no_ddl(
    previous_revision_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    engine = previous_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    if direction == "downgrade":
        _migrate(engine, "downgrade", _PREVIOUS)
        _migrate(engine, "stamp", _REVISION)
        target = _PREVIOUS
    else:
        _migrate(engine, "stamp", _PREVIOUS)
        target = _REVISION
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        _migrate(engine, direction, target)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert any("alembic_version" in statement.lower() for statement in statements)
    assert not any(
        re.match(r"\s*(CREATE|ALTER|DROP)\b", statement, re.IGNORECASE) for statement in statements
    )


def test_downgrade_retries_after_lost_stamp(
    ticket_store_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ticket_store_engine
    store = _store(engine, monkeypatch)
    project = uuid4().hex
    ticket_id = _insert_legacy_ticket(engine, project)
    _migrate(engine, "upgrade", _REVISION)
    with workspace_scope(0):
        ticket = store.get_ticket(project, ticket_id)
        assert ticket is not None
    upgraded = _ticket_schema_and_rows(engine)

    def interrupt_stamp(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected interruption before stamp")

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", interrupt_stamp)
        with pytest.raises(RuntimeError, match="injected interruption"):
            _migrate(engine, "downgrade", _PREVIOUS)
    assert _ticket_schema_and_rows(engine) == upgraded
    _migrate(engine, "downgrade", _PREVIOUS)
    with engine.connect() as conn:
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _PREVIOUS
        )
    assert not sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    assert _ticket_schema_and_rows(engine) == upgraded
    with workspace_scope(0):
        assert store.get_ticket(project, ticket.id) == ticket
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


def test_downgrade_in_caller_owned_transaction(postgres_revision_engine: sa.Engine) -> None:
    engine = postgres_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    with engine.begin() as conn:
        config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _PREVIOUS
        )
        conn.rollback()
    _assert_schema(engine)


def test_model_loads_owner_and_defers_unused_filter_columns() -> None:
    mapper = sa.inspect(SqlProjectTicket)
    for name in _COLUMNS:
        prop = mapper.attrs[name]
        if name == "owner_id":
            assert not prop.deferred and not prop.raiseload
        else:
            assert prop.deferred and prop.raiseload
        column = SqlProjectTicket.__table__.c[name]
        assert column.type.should_evaluate_none
        assert column.nullable and column.default is None and column.server_default is None


def test_ticket_store_requires_owner_column_and_defers_other_filters(
    ticket_store_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ticket_store_engine
    store = _store(engine, monkeypatch)
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if re.search(
            r"\b(?:FROM|INTO|UPDATE|JOIN)\s+[`\"]?project_tickets\b", statement, re.IGNORECASE
        ):
            statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        with workspace_scope(0):
            project, session_id = uuid4().hex, uuid4().hex
            ticket_id = _insert_legacy_ticket(engine, project)
            with pytest.raises(sa.exc.DBAPIError, match="owner_id"):
                store.get_ticket(project, ticket_id)
            for column in _COLUMNS[1:]:
                assert not any(re.search(rf"\b{column}\b", stmt) for stmt in statements)
            _migrate(engine, "upgrade", _REVISION)
            legacy = store.get_ticket(project, ticket_id)
            assert legacy is not None and legacy.owner_id is None
            assert store.list_tickets(project).items == [legacy]
            assert store.delete_ticket(project, ticket_id)
            actor = EventActor(user_id="owner@example.com")
            ticket = store.create_ticket(
                project,
                title="Upgraded schema",
                description="Details",
                stage_id="open",
                actor=actor,
            )
            assert store.get_ticket(project, ticket.id) == ticket
            assert store.list_tickets(project).items == [ticket]
            assert store.list_tickets(project, stage_id="open").items == [ticket]
            assert store.update_ticket(
                project, ticket.id, title="Updated", stage_id="review", actor=actor
            )
            assert store.append_event(
                project, ticket.id, kind="comment", payload={"text": "Hello"}, actor=actor
            )
            assert store.list_events(project, ticket.id).items
            assert store.latest_event(project, ticket.id, "comment")
            assert store.link_session(project, ticket.id, session_id)
            assert store.ticket_sessions(project, ticket.id).items
            assert store.unlink_session(project, ticket.id, session_id)
            assert store.delete_ticket(project, ticket.id)
            store.create_ticket(
                project, title="Delete project", description="", stage_id="open", actor=actor
            )
            store.delete_project_tickets(project)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    for column in _COLUMNS:
        selects = [stmt for stmt in statements if stmt.lstrip().upper().startswith("SELECT")]
        assert any(re.search(rf"\b{column}\b", statement) for statement in selects) == (
            column == "owner_id"
        )
        assert any(
            re.search(rf"\b{column}\b", statement)
            for statement in statements
            if statement.lstrip().upper().startswith(("INSERT", "UPDATE"))
        )
    for verb in ("SELECT", "INSERT", "UPDATE", "DELETE"):
        assert any(statement.lstrip().upper().startswith(verb) for statement in statements)

    explicit_project = uuid4().hex
    with engine.begin() as conn:
        conn.execute(
            SqlProject.__table__.insert().values(
                workspace_id=0,
                id=explicit_project,
                name="Explicit project",
                user_id="owner@example.com",
                created_at=1,
                updated_at=1,
                config=None,
            )
        )
    with workspace_scope(0):
        ticket = store.create_ticket(
            explicit_project,
            title="Explicit",
            description="",
            stage_id="open",
            actor=EventActor(user_id="owner@example.com"),
        )
        with Session(engine) as session:
            row = session.get(SqlProjectTicket, (0, ticket.project_id, ticket.id))
            assert row is not None
            assert row.owner_id is None
            for name in _COLUMNS[1:]:
                with pytest.raises(sa.exc.InvalidRequestError, match="raiseload"):
                    getattr(row, name)
            row.owner_id, row.assignee_id, row.kind = "owner@example.com", uuid4().hex, None
            expected = (row.owner_id, row.assignee_id, row.kind)
            session.commit()
        with Session(engine) as session:
            loaded = session.execute(
                sa.select(SqlProjectTicket).options(
                    *(undefer(getattr(SqlProjectTicket, name)) for name in _COLUMNS)
                )
            ).scalar_one()
            assert (loaded.owner_id, loaded.assignee_id, loaded.kind) == expected


@pytest.fixture(params=["sqlite", "cloudflare_d1+local_sqlite"])
def autocommitting_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[sa.Engine]:
    """Run SQLite and the existing D1 shim with every statement committed."""
    import importlib

    # Reuse the local D1 dialect and Alembic registration from the migration tests.
    importlib.import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "autocommit.db"
    command.upgrade(_build_alembic_config(f"sqlite:///{path}"), _PREVIOUS)
    engine = sa.create_engine(f"{request.param}:///{path}").execution_options(
        isolation_level="AUTOCOMMIT"
    )
    try:
        tickets = sa.Table("project_tickets", sa.MetaData(), autoload_with=engine)
        with engine.connect() as conn:
            for number in range(3):
                conn.execute(
                    tickets.insert().values(
                        workspace_id=0,
                        project_id=b"p" * 16,
                        id=number.to_bytes(16, "big"),
                        title=f"Ticket {number}".encode(),
                        description=b"Keep every row",
                        stage_id="open",
                        tags=b"[]",
                        related_ids=None,
                        latest_update=b"",
                        requested_by=None,
                        comment_count=0,
                        next_event_position=0,
                        created_at=number,
                        updated_at=number,
                    )
                )
        yield engine
    finally:
        engine.dispose()


def _ticket_schema_and_rows(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    with engine.connect() as conn:
        rows = [
            tuple(row)
            for row in conn.execute(sa.text("SELECT * FROM project_tickets ORDER BY id"))
        ]
    return {
        **_checks_and_indexes(engine),
        "columns": [
            (column["name"], str(column["type"]), column["nullable"], column["default"])
            for column in inspector.get_columns("project_tickets")
        ],
        "primary_key": inspector.get_pk_constraint("project_tickets"),
        "rows": rows,
    }


@pytest.mark.parametrize("event", ["before_cursor_execute", "after_cursor_execute"])
def test_autocommitting_downgrade_preserves_rows_across_interruption(
    autocommitting_engine: sa.Engine, event: str
) -> None:
    """A retry and an intervening upgrade command never replace the ticket table."""
    engine = autocommitting_engine
    _migrate(engine, "upgrade", _REVISION)
    with engine.connect() as conn:
        conn.execute(
            sa.text(
                "UPDATE project_tickets SET owner_id=:owner, assignee_id=:assignee, kind=:kind "
                "WHERE workspace_id=0 AND project_id=:project AND id=:ticket"
            ),
            {
                "owner": "owner@example.com",
                "assignee": b"a" * 16,
                "kind": "task",
                "project": b"p" * 16,
                "ticket": bytes(16),
            },
        )
    upgraded = _ticket_schema_and_rows(engine)
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(" ".join(statement.replace('"', "").split()).upper())

    def interrupt(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if statement.upper().startswith("UPDATE ALEMBIC_VERSION"):
            raise RuntimeError("injected version-stamp interruption")

    sa.event.listen(engine, "before_cursor_execute", record)
    sa.event.listen(engine, event, interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected version-stamp interruption"):
            _migrate(engine, "downgrade", _PREVIOUS)
    finally:
        sa.event.remove(engine, event, interrupt)
    try:
        assert _ticket_schema_and_rows(engine) == upgraded
        with engine.connect() as conn:
            expected = _PREVIOUS if event == "after_cursor_execute" else _REVISION
            assert (
                conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
                == expected
            )
        _migrate(engine, "upgrade", _REVISION)
        assert _ticket_schema_and_rows(engine) == upgraded
        _migrate(engine, "downgrade", _PREVIOUS)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert any(statement.startswith("UPDATE ALEMBIC_VERSION") for statement in statements)
    assert not any(
        "PROJECT_TICKETS" in statement
        and re.match(r"(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE)\b", statement)
        for statement in statements
    )
    assert not sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    assert _ticket_schema_and_rows(engine) == upgraded
    with engine.connect() as conn:
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _PREVIOUS
        )
    _migrate(engine, "upgrade", _REVISION)
    assert _ticket_schema_and_rows(engine) == upgraded
