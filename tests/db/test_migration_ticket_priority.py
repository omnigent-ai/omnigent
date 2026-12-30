"""Ticket priority DDL preserves legacy writes, bounded values and retry-safe rollback."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProjectTicket, workspace_scope
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, seal, seal_text
from omnigent.db.utils import _build_alembic_config
from tests._helpers.migrations import migration_connection, scratch_migration_engine
from tests._helpers.statements import recorded_statements

_PREVIOUS = "3fd1939f09ed"
_REVISION = "0d7f9b3e6a21"
_HOST_INDEX_REVISION = "28eafbe861ff"
_MERGE_REVISION = "ca0c0455121a"
_TABLE = "project_tickets"
_INDEX = "ix_project_tickets_stage_priority"
_INDEX_COLUMNS = ["workspace_id", "project_id", "stage_id", "priority", "created_at", "id"]


def _migrate(engine: sa.Engine, step: str, target: str) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        getattr(command, step)(config, target)


@pytest.fixture
def previous_revision_engine(tmp_path: Path) -> Iterator[sa.Engine]:
    """Never rewind the shared worker database."""
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
    cockroachdb = sa.engine.make_url(root_uri or "sqlite://").get_backend_name() == "cockroachdb"
    with scratch_migration_engine(
        tmp_path / "tickets.db", "base" if cockroachdb else _PREVIOUS, root_uri=root_uri
    ) as engine:
        if cockroachdb:
            # Production bootstraps CockroachDB from metadata instead of historical DDL.
            metadata = sa.MetaData()
            tickets = SqlProjectTicket.__table__.to_metadata(metadata)
            tickets.indexes.remove(
                next(index for index in tickets.indexes if index.name == _INDEX)
            )
            tickets.indexes.remove(
                next(
                    index
                    for index in tickets.indexes
                    if index.name == "ix_project_tickets_ask_open"
                )
            )
            tickets._columns.remove(tickets.c.priority)
            tickets._columns.remove(tickets.c.ask_open_at)
            for constraint in list(tickets.constraints):
                if isinstance(constraint, sa.CheckConstraint):
                    tickets.constraints.remove(constraint)
            with migration_connection(engine) as connection:
                metadata.create_all(connection)
            _migrate(engine, "stamp", _PREVIOUS)
        yield engine


@pytest.fixture
def column_only_engine(previous_revision_engine: sa.Engine) -> sa.Engine:
    engine = previous_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    tickets = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    index = next(index for index in tickets.indexes if index.name == _INDEX)
    with migration_connection(engine) as connection:
        index.drop(connection)
    _migrate(engine, "stamp", _PREVIOUS)
    return engine


@pytest.fixture
def postgres_column_only_engine(request: pytest.FixtureRequest) -> sa.Engine:
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
    if sa.engine.make_url(root_uri or "sqlite://").get_backend_name() != "postgresql":
        pytest.skip("requires configured PostgreSQL")
    return request.getfixturevalue("column_only_engine")


def _insert_legacy_ticket(engine: sa.Engine, number: int) -> None:
    # Reflection keeps the ORM's defaults out of the older writer's insert.
    tickets = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    with engine.begin() as connection:
        connection.execute(
            tickets.insert().values(
                workspace_id=0,
                project_id=b"p" * 16,
                id=number.to_bytes(16, "big"),
                title=seal_text("title", domain=FACTORY_ENVELOPE_DOMAIN),
                description=seal_text("description", domain=FACTORY_ENVELOPE_DOMAIN),
                stage_id="open",
                tags=seal([], domain=FACTORY_ENVELOPE_DOMAIN),
                latest_update=seal_text("", domain=FACTORY_ENVELOPE_DOMAIN),
                comment_count=0,
                next_event_position=0,
                created_at=number,
                updated_at=number,
            )
        )


def _schema(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    return {
        "columns": [
            (column["name"], str(column["type"]), column["nullable"], column["default"])
            for column in inspector.get_columns(_TABLE)
        ],
        "indexes": sorted(
            (index["name"], tuple(index["column_names"]), bool(index["unique"]))
            for index in inspector.get_indexes(_TABLE)
        ),
        "checks": sorted(
            (check["name"], " ".join(check["sqltext"].split()))
            for check in inspector.get_check_constraints(_TABLE)
        ),
    }


def test_existing_and_legacy_rows_default_to_zero(previous_revision_engine: sa.Engine) -> None:
    engine = previous_revision_engine
    _insert_legacy_ticket(engine, 1)
    _migrate(engine, "upgrade", _REVISION)
    _assert_priority_index(engine)
    _insert_legacy_ticket(engine, 2)

    tickets = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    with engine.connect() as connection:
        values = dict(
            connection.execute(sa.select(tickets).where(tickets.c.created_at == 2))
            .mappings()
            .one()
        )
    values.update(id=(3).to_bytes(16, "big"), priority=None)
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
        connection.execute(tickets.insert().values(**values))

    with engine.connect() as connection:
        assert connection.execute(
            sa.text("SELECT created_at, priority FROM project_tickets ORDER BY created_at")
        ).all() == [(1, 0), (2, 0)]
    priority = next(
        column for column in sa.inspect(engine).get_columns(_TABLE) if column["name"] == "priority"
    )
    assert priority["nullable"] is False
    assert priority["default"] is not None
    assert isinstance(priority["type"], sa.Integer)


def test_upgrade_and_compatibility_rollback_preserve_schema_and_values(
    previous_revision_engine: sa.Engine,
) -> None:
    engine = previous_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    _insert_legacy_ticket(engine, 1)
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE project_tickets SET priority = 4"))
    upgraded = _schema(engine)

    # A lost version stamp must be recoverable after the DDL has already committed.
    _migrate(engine, "stamp", _PREVIOUS)
    _migrate(engine, "upgrade", _REVISION)
    assert _schema(engine) == upgraded
    _migrate(engine, "downgrade", _PREVIOUS)
    assert _schema(engine) == upgraded
    _insert_legacy_ticket(engine, 2)
    _migrate(engine, "upgrade", _REVISION)
    assert _schema(engine) == upgraded
    with engine.connect() as connection:
        assert connection.execute(
            sa.text("SELECT created_at, priority FROM project_tickets ORDER BY created_at")
        ).all() == [(1, 4), (2, 0)]


def _assert_priority_index(engine: sa.Engine) -> None:
    index = next(
        index for index in sa.inspect(engine).get_indexes(_TABLE) if index["name"] == _INDEX
    )
    assert index["column_names"] == _INDEX_COLUMNS
    assert not index["unique"]
    default_sorting = (
        dict.fromkeys(_INDEX_COLUMNS, ("nulls_first",))
        if engine.dialect.name == "cockroachdb"
        else {}
    )
    assert (index.get("column_sorting") or {}) in ({}, default_sorting)


def test_d1_upgrade_reruns_after_a_lost_stamp(tmp_path: Path) -> None:
    import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    path = tmp_path / "d1.db"
    with scratch_migration_engine(path, _PREVIOUS, root_uri=None):
        engine = sa.create_engine(f"cloudflare_d1+local_sqlite:///{path}")
        try:
            _migrate(engine, "upgrade", _REVISION)
            upgraded = _schema(engine)
            _migrate(engine, "stamp", _PREVIOUS)
            _migrate(engine, "upgrade", _REVISION)
            assert _schema(engine) == upgraded
        finally:
            engine.dispose()


def test_orm_insert_priority_uses_one_statement(previous_revision_engine: sa.Engine) -> None:
    engine = previous_revision_engine
    _migrate(engine, "upgrade", _REVISION)
    ticket = SqlProjectTicket(
        workspace_id=0,
        project_id="1" * 32,
        id="2" * 32,
        title="title",
        description="description",
        stage_id="open",
        labels=[],
        latest_update="",
        comment_count=0,
        next_event_position=0,
        created_at=1,
        updated_at=1,
    )
    with workspace_scope(0), Session(engine) as session:
        with recorded_statements(engines=[engine]) as statements:
            session.add(ticket)
            session.flush()
            if engine.dialect.insert_returning:
                assert ticket.priority == 0
            else:
                # Without RETURNING, raiseload prevents a lazy SELECT for the default.
                with pytest.raises(sa.exc.InvalidRequestError, match="raiseload"):
                    _ = ticket.priority
        statements = [
            statement
            for statement in statements
            if statement.split(None, 1)[0].upper() not in {"BEGIN", "COMMIT", "SAVEPOINT", "SET"}
        ]
        assert len(statements) == 1, statements
        match = re.fullmatch(
            r"INSERT INTO project_tickets \(([^)]+)\) VALUES \((.*?)\)(?: RETURNING (.+))?",
            statements[0],
        )
        assert match is not None, statements
        columns = [
            "workspace_id",
            "project_id",
            "id",
            "title",
            "description",
            "stage_id",
            "tags",
            "related_ids",
            "latest_update",
            "requested_by",
            "comment_count",
            "next_event_position",
            "created_at",
            "updated_at",
        ]
        assert match[1].split(", ") == columns
        placeholders = match[2].split(", ")
        assert len(placeholders) == len(columns)
        for name, placeholder in zip(columns, placeholders, strict=True):
            expected_bind = (
                f"%({name})s"
                if engine.dialect.paramstyle == "pyformat"
                else "%s"
                if engine.dialect.paramstyle == "format"
                else "?"
            )
            assert placeholder.split("::", 1)[0] == expected_bind
        if engine.dialect.insert_returning:
            assert match[3] in {"priority", "project_tickets.priority"}
        else:
            assert match[3] is None
        assert session.execute(sa.text("SELECT priority FROM project_tickets")).scalar_one() == 0


def test_upgrade_completes_after_column_creation(column_only_engine: sa.Engine) -> None:
    engine = column_only_engine
    assert "priority" in {column["name"] for column in sa.inspect(engine).get_columns(_TABLE)}
    assert not sa.inspect(engine).has_index(_TABLE, _INDEX)
    _insert_legacy_ticket(engine, 1)
    _migrate(engine, "upgrade", _REVISION)
    _assert_priority_index(engine)
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT priority FROM project_tickets")).scalar_one() == 0
        )


def test_postgres_rebuilds_invalid_index(postgres_column_only_engine: sa.Engine) -> None:
    engine = postgres_column_only_engine
    _insert_legacy_ticket(engine, 1)
    _insert_legacy_ticket(engine, 2)
    valid_index = sa.text(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name"
    )
    parameters = {"table": _TABLE, "name": _INDEX}
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        with pytest.raises(sa.exc.IntegrityError):
            connection.execute(
                sa.text(
                    f"CREATE UNIQUE INDEX CONCURRENTLY {_INDEX} ON {_TABLE} "
                    "(workspace_id, project_id, stage_id)"
                )
            )
        assert connection.execute(valid_index, parameters).scalar_one() is False

    _migrate(engine, "upgrade", _REVISION)
    _assert_priority_index(engine)
    with engine.connect() as connection:
        assert connection.execute(valid_index, parameters).scalar_one() is True


def test_priority_reads_are_deferred_before_and_after_upgrade(
    previous_revision_engine: sa.Engine,
) -> None:
    engine = previous_revision_engine
    _insert_legacy_ticket(engine, 1)
    for target in (_PREVIOUS, _REVISION):
        _migrate(engine, "upgrade", target)
        with workspace_scope(0), Session(engine) as session:
            ticket = session.get(
                SqlProjectTicket, (0, (b"p" * 16).hex(), (1).to_bytes(16, "big").hex())
            )
            assert ticket is not None
            assert "priority" not in ticket.__dict__
            with pytest.raises(sa.exc.InvalidRequestError, match="raiseload"):
                _ = ticket.priority


@pytest.mark.parametrize("value", ["not-an-integer", 1.5])
def test_sqlite_priority_rejects_absent_or_noninteger_values(
    previous_revision_engine: sa.Engine, value: object
) -> None:
    engine = previous_revision_engine
    if engine.dialect.name not in {"sqlite", "cloudflare_d1"}:
        pytest.skip("SQLite-family type checks")
    _migrate(engine, "upgrade", _REVISION)
    _insert_legacy_ticket(engine, 1)
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE project_tickets SET priority = :value"), {"value": value}
        )


@pytest.mark.parametrize(
    "starting_revision",
    [_PREVIOUS, _REVISION, _HOST_INDEX_REVISION],
    ids=["before-both", "ticket-priority-branch", "host-index-branch"],
)
def test_merge_reconciles_ticket_priority_and_host_index_branches(
    tmp_path: Path, starting_revision: str
) -> None:
    """A database on either branch, or neither, gains both schemas and one version row."""
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
    if sa.engine.make_url(root_uri or "sqlite://").get_backend_name() == "cockroachdb":
        pytest.skip("CockroachDB bootstraps from metadata, not historical DDL")
    with scratch_migration_engine(
        tmp_path / "merge.db", starting_revision, root_uri=root_uri
    ) as engine:
        _migrate(engine, "upgrade", _MERGE_REVISION)

        inspector = sa.inspect(engine)
        assert "priority" in {c["name"] for c in inspector.get_columns(_TABLE)}
        assert _INDEX in {i["name"] for i in inspector.get_indexes(_TABLE)}
        assert "ix_scheduled_tasks_host_id" in {
            i["name"] for i in inspector.get_indexes("scheduled_tasks")
        }
        with engine.connect() as connection:
            assert connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalars().all() == [_MERGE_REVISION]

        _migrate(engine, "downgrade", _REVISION)
        with engine.connect() as connection:
            assert set(
                connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars()
            ) == {_REVISION, _HOST_INDEX_REVISION}
