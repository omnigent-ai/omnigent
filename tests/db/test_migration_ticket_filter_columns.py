"""Ticket filter DDL is additive, retry-safe, and optional for current stores."""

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
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlProjectTicketSession,
    workspace_scope,
)
from omnigent.db.utils import _build_alembic_config
from omnigent.factory import ticket_store
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore

_PREVIOUS = "130b0e8d0e13"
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
    if (
        engine.dialect.name == "cockroachdb"
        or engine.get_execution_options().get("isolation_level") == "AUTOCOMMIT"
    ):
        # Preserve the supplied autocommit transport or the server's CRDB transaction.
        with engine.connect() as conn:
            if engine.dialect.name == "cockroachdb":
                conn.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            config.attributes["connection"] = conn
            getattr(command, step)(config, target)
            conn.commit()
    else:
        getattr(command, step)(config, target)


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
                if index.name in _INDEXES:
                    table.indexes.remove(index)
            for column in _COLUMNS:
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
        for model in (SqlProjectTicketEvent, SqlProjectTicketSession):
            table = model.__table__.to_metadata(metadata)
            for constraint in list(table.constraints):
                if isinstance(constraint, sa.CheckConstraint):
                    table.constraints.remove(constraint)
        with engine.connect() as conn:
            conn.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            metadata.create_all(conn)
            conn.commit()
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
    return SqlAlchemyProjectTicketStore(engine.url.render_as_string(hide_password=False))


def test_upgrade_preserves_rows_and_downgrade_can_upgrade_again(
    ticket_store_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ticket_store_engine
    store = _store(engine, monkeypatch)
    project = uuid4().hex
    actor = EventActor(user_id="owner@example.com")
    with workspace_scope(0):
        ticket = store.create_ticket(
            project, title="Keep this ticket", description="Details", stage_id="open", actor=actor
        )
    before = {c["name"] for c in sa.inspect(engine).get_columns("project_tickets")}
    checks_and_indexes = _checks_and_indexes(engine)
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    assert {c["name"] for c in sa.inspect(engine).get_columns("project_tickets")} == before | set(
        _COLUMNS
    )
    with engine.connect() as conn:
        assert tuple(
            conn.execute(sa.text("SELECT owner_id, assignee_id, kind FROM project_tickets")).one()
        ) == (None, None, None)
    _migrate(engine, "downgrade", _PREVIOUS)
    assert {c["name"] for c in sa.inspect(engine).get_columns("project_tickets")} == before
    assert _checks_and_indexes(engine) == checks_and_indexes
    assert not set(_INDEXES) & {
        i["name"] for i in sa.inspect(engine).get_indexes("project_tickets")
    }
    with workspace_scope(0):
        assert store.get_ticket(project, ticket.id) == ticket
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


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
        if re.match(r"\s*(CREATE|ALTER|DROP)\b", statement, re.IGNORECASE):
            statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        _migrate(engine, direction, target)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert statements == []


def test_downgrade_retries_after_lost_stamp(
    ticket_store_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ticket_store_engine
    checks_and_indexes = _checks_and_indexes(engine)
    store = _store(engine, monkeypatch)
    project = uuid4().hex
    with workspace_scope(0):
        ticket = store.create_ticket(
            project,
            title="Survive an interrupted downgrade",
            description="Keep this row",
            stage_id="open",
            actor=EventActor(user_id="owner@example.com"),
        )
    _migrate(engine, "upgrade", _REVISION)
    update_to_step = HeadMaintainer.update_to_step
    calls = 0

    def interrupt_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("injected interruption before stamp")
        return update_to_step(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(HeadMaintainer, "update_to_step", interrupt_once)
        with pytest.raises(RuntimeError, match="injected interruption"):
            _migrate(engine, "downgrade", _PREVIOUS)
        if engine.dialect.name == "sqlite":
            assert sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
            with engine.connect() as conn:
                assert (
                    conn.execute(
                        sa.text("SELECT count(*) FROM _alembic_tmp_project_tickets")
                    ).scalar_one()
                    == 0
                )
        _migrate(engine, "downgrade", _PREVIOUS)
    assert calls == 2
    assert not sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    assert _checks_and_indexes(engine) == checks_and_indexes
    with workspace_scope(0):
        assert store.get_ticket(project, ticket.id) == ticket
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


def test_postgres_repairs_invalid_indexes(postgres_revision_engine: sa.Engine) -> None:
    engine = postgres_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    with engine.begin() as conn:
        for name in _INDEXES:
            conn.execute(
                sa.text(
                    "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": name},
            )
    _migrate(engine, "stamp", _PREVIOUS)
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    with engine.connect() as conn:
        for name in _INDEXES:
            assert conn.execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                {"name": name},
            ).scalar_one()


def test_downgrade_in_caller_owned_transaction(postgres_revision_engine: sa.Engine) -> None:
    engine = postgres_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    with engine.begin() as conn:
        config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
        config.attributes["connection"] = conn
        command.downgrade(config, _PREVIOUS)
        assert "owner_id" not in {
            c["name"] for c in sa.inspect(conn).get_columns("project_tickets")
        }
        conn.rollback()
    _assert_schema(engine)


def test_model_defers_unset_filter_columns() -> None:
    mapper = sa.inspect(SqlProjectTicket)
    for name in _COLUMNS:
        prop = mapper.attrs[name]
        assert prop.deferred and prop.raiseload
        column = SqlProjectTicket.__table__.c[name]
        assert column.type.should_evaluate_none
        assert column.nullable and column.default is None and column.server_default is None


def test_ticket_store_works_before_and_after_filter_columns(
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
            actor = EventActor(user_id="owner@example.com")
            ticket = store.create_ticket(
                project, title="Old schema", description="Details", stage_id="open", actor=actor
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
        assert not any(re.search(rf"\b{column}\b", statement) for statement in statements)
    for verb in ("SELECT", "INSERT", "UPDATE", "DELETE"):
        assert any(statement.lstrip().upper().startswith(verb) for statement in statements)

    _migrate(engine, "upgrade", _REVISION)
    with workspace_scope(0):
        ticket = store.create_ticket(
            uuid4().hex,
            title="Explicit",
            description="",
            stage_id="open",
            actor=EventActor(user_id="owner@example.com"),
        )
        with Session(engine) as session:
            row = session.get(SqlProjectTicket, (0, ticket.project_id, ticket.id))
            assert row is not None
            for name in _COLUMNS:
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


@pytest.mark.parametrize(
    "interruption", ["before_drop", "after_drop", "before_rename", "after_rename"]
)
def test_autocommitting_downgrade_recovers_rebuild_interruption(
    autocommitting_engine: sa.Engine, interruption: str
) -> None:
    """An autocommitted drop or rename must preserve all rows and restore indexes."""
    engine = autocommitting_engine
    previous = _ticket_schema_and_rows(engine)
    _migrate(engine, "upgrade", _REVISION)
    rebuilds = 0

    def interrupt(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        nonlocal rebuilds
        normalized = " ".join(statement.replace('"', "").split()).upper()
        if normalized.startswith("CREATE TABLE _ALEMBIC_TMP_PROJECT_TICKETS"):
            rebuilds += 1
        target = (
            "DROP TABLE PROJECT_TICKETS"
            if interruption.endswith("drop")
            else "ALTER TABLE _ALEMBIC_TMP_PROJECT_TICKETS RENAME TO PROJECT_TICKETS"
        )
        if normalized == target:
            raise RuntimeError("injected rebuild interruption")

    event = (
        "before_cursor_execute" if interruption.startswith("before") else "after_cursor_execute"
    )
    sa.event.listen(engine, event, interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected rebuild interruption"):
            _migrate(engine, "downgrade", _PREVIOUS)
    finally:
        sa.event.remove(engine, event, interrupt)
    assert rebuilds == 1
    original_exists = sa.inspect(engine).has_table("project_tickets")
    temporary_exists = sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    assert original_exists == (interruption in {"before_drop", "after_rename"})
    assert temporary_exists == (interruption != "after_rename")
    survivor = "project_tickets" if original_exists else "_alembic_tmp_project_tickets"
    with engine.connect() as conn:
        assert conn.execute(sa.text(f"SELECT count(*) FROM {survivor}")).scalar_one() == 3
    if interruption == "after_rename":
        assert not sa.inspect(engine).get_indexes("project_tickets")
        assert not set(_COLUMNS) & {
            column["name"] for column in sa.inspect(engine).get_columns("project_tickets")
        }
    _migrate(engine, "downgrade", _PREVIOUS)
    assert not sa.inspect(engine).has_table("_alembic_tmp_project_tickets")
    assert _ticket_schema_and_rows(engine) == previous
    with engine.connect() as conn:
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _PREVIOUS
        )


def test_autocommitting_downgrade_refuses_missing_tables(
    autocommitting_engine: sa.Engine,
) -> None:
    engine = autocommitting_engine
    _migrate(engine, "upgrade", _REVISION)
    with engine.connect() as conn:
        conn.execute(sa.text("DROP TABLE project_tickets"))
        before = conn.execute(sa.text("SELECT * FROM sqlite_master ORDER BY type, name")).all()
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if re.match(r"\s*(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE)\b", statement, re.IGNORECASE):
            statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        with pytest.raises(
            RuntimeError,
            match="neither project_tickets nor _alembic_tmp_project_tickets exists",
        ):
            _migrate(engine, "downgrade", _PREVIOUS)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert statements == []
    with engine.connect() as conn:
        assert (
            conn.execute(sa.text("SELECT * FROM sqlite_master ORDER BY type, name")).all()
            == before
        )
        assert (
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _REVISION
        )


def test_downgrade_ignores_later_model_indexes(
    autocommitting_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Future model indexes must not change the schema restored by this revision."""
    engine = autocommitting_engine
    previous = _ticket_schema_and_rows(engine)
    _migrate(engine, "upgrade", _REVISION)
    table = SqlProjectTicket.metadata.tables["project_tickets"]
    # Index attaches itself to the table; restore the original set after the probe.
    monkeypatch.setattr(table, "indexes", set(table.indexes))
    extra_index = sa.Index(
        "ix_project_tickets_future_probe",
        table.c.workspace_id,
        table.c.project_id,
        table.c.updated_at,
    )
    assert extra_index in table.indexes
    _migrate(engine, "downgrade", _PREVIOUS)
    indexes = {index["name"] for index in sa.inspect(engine).get_indexes("project_tickets")}
    assert extra_index.name not in indexes
    assert indexes == set(previous["indexes"])
    assert _ticket_schema_and_rows(engine) == previous
