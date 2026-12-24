"""Ticket priority DDL preserves legacy writes, bounded values and retry-safe rollback."""

from __future__ import annotations

import os
from collections.abc import Iterator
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

_PREVIOUS = "4ba762d9ce13"
_REVISION = "0d7f9b3e6a21"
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
            tickets._columns.remove(tickets.c.priority)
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


@pytest.mark.parametrize(
    ("columns", "unique", "semantics"),
    [
        pytest.param(_INDEX_COLUMNS[:-1], False, None, id="missing-id"),
        pytest.param(
            [*_INDEX_COLUMNS[:3], "created_at", "priority", "id"], False, None, id="reordered"
        ),
        pytest.param(_INDEX_COLUMNS, True, None, id="unique"),
        pytest.param(_INDEX_COLUMNS, False, "partial", id="partial"),
        pytest.param(_INDEX_COLUMNS, False, "descending", id="descending"),
        pytest.param(_INDEX_COLUMNS, False, "include", id="include"),
        pytest.param(_INDEX_COLUMNS, False, "non-btree", id="non-btree"),
        pytest.param(_INDEX_COLUMNS, False, "sqlite-nocase", id="sqlite-nocase"),
        pytest.param(_INDEX_COLUMNS, False, "postgres-collation", id="postgres-collation"),
        pytest.param(_INDEX_COLUMNS, False, "postgres-opclass", id="postgres-opclass"),
    ],
)
def test_upgrade_rejects_wrong_existing_index(
    column_only_engine: sa.Engine, columns: list[str], unique: bool, semantics: str | None
) -> None:
    engine = column_only_engine
    dialect_name = engine.dialect.name
    if semantics == "partial" and dialect_name not in {"sqlite", "postgresql", "cockroachdb"}:
        pytest.skip("partial indexes require SQLite, PostgreSQL or CockroachDB")
    if semantics in {"include", "non-btree", "postgres-collation", "postgres-opclass"}:
        if dialect_name != "postgresql":
            pytest.skip("requires PostgreSQL index semantics")
    if semantics == "sqlite-nocase" and dialect_name != "sqlite":
        pytest.skip("requires SQLite NOCASE collation")
    tickets = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    expressions: list[sa.ColumnElement[Any]] = [tickets.c[name] for name in columns]
    options: dict[str, Any] = {}
    if semantics == "partial":
        option = "sqlite_where" if dialect_name == "sqlite" else "postgresql_where"
        options[option] = sa.text("priority > 0")
    elif semantics == "descending":
        expressions[-1] = expressions[-1].desc()
    elif semantics == "include":
        options["postgresql_include"] = ["updated_at"]
    elif semantics == "non-btree":
        options["postgresql_using"] = "brin"
    elif semantics == "sqlite-nocase":
        expressions[2] = tickets.c.stage_id.collate("NOCASE")
    elif semantics == "postgres-opclass":
        options["postgresql_ops"] = {"stage_id": "text_pattern_ops"}
    with migration_connection(engine) as connection:
        if semantics == "postgres-collation":
            collation = connection.execute(
                sa.text(
                    "SELECT c.collname FROM pg_attribute a JOIN pg_collation c "
                    "ON c.oid <> a.attcollation "
                    "WHERE a.attrelid = to_regclass(:table) AND a.attname = 'stage_id' "
                    "AND c.collname IN ('C', 'POSIX') ORDER BY c.collname LIMIT 1"
                ),
                {"table": _TABLE},
            ).scalar_one()
            expressions[2] = tickets.c.stage_id.collate(collation)
        sa.Index(_INDEX, *expressions, unique=unique, **options).create(connection)

    with pytest.raises(
        RuntimeError,
        match=(
            rf"{_INDEX} exists with columns=.*; expected columns .*; "
            "drop it and rerun the migration"
        ),
    ) as error:
        _migrate(engine, "upgrade", _REVISION)
    message = str(error.value)
    if semantics == "partial":
        assert "partial=True" in message
    elif semantics == "descending":
        if dialect_name == "postgresql":
            assert "indoption=[0, 0, 0, 0, 0, 3]" in message
        else:
            assert "column_sorting=" in message
            assert "'desc'" in message
    elif semantics == "include":
        assert "include_columns=True" in message
    elif semantics == "non-btree":
        assert "access_method='brin'" in message
    elif semantics == "sqlite-nocase":
        assert "collations={'stage_id': 'NOCASE'}" in message
    elif semantics == "postgres-collation":
        assert "default_collations=False" in message
    elif semantics == "postgres-opclass":
        assert "default_opclasses=False" in message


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
