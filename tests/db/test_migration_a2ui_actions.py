"""The A2UI waiter and action ledger migration (a21c0e5f7a02) and the models it must match.

Checks both schema paths (the migration and the ORM metadata) for each table's
columns, primary key, indexes, SQLite-family bounds and MySQL types, and steps a
scratch database on the lane's engine through the upgrade and the downgrade.
"""

from __future__ import annotations

from collections.abc import Iterator
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Engine

from omnigent.db.db_models import SqlA2uiAction, SqlA2uiWaiter
from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from tests.db.test_migration_a2ui_surfaces import _PARENTS as _REGISTRY_PARENTS
from tests.db.test_migration_a2ui_surfaces import _Database, _offline_sql, full_row_bytes

_MIGRATION = import_module(
    "omnigent.db.migrations.versions.a21c0e5f7a02_add_a2ui_waiters_and_actions"
)
_PARENT = _MIGRATION.down_revision
assert isinstance(_PARENT, str)
# Per table: its model, columns in order as (name, MySQL type, nullable), primary
# key and indexes.
_TABLES: dict[str, dict[str, Any]] = {
    "a2ui_waiters": {
        "model": SqlA2uiWaiter,
        "columns": [
            ("workspace_id", "BIGINT", False),
            ("conversation_id", "BINARY(16)", False),
            ("waiter_id", "BINARY(16)", False),
            ("instance_ids", "VARBINARY(2048)", False),
            ("status", "SMALLINT", False),
            ("action_id", "BINARY(16)", True),
            ("expires_at", "BIGINT", False),
            ("created_at", "BIGINT", False),
        ],
        "primary_key": ["workspace_id", "conversation_id", "waiter_id"],
        "indexes": {
            "ix_a2ui_waiters_status": [
                "workspace_id",
                "conversation_id",
                "status",
                "created_at",
                "waiter_id",
            ],
            "ix_a2ui_waiters_expiry": [
                "status",
                "expires_at",
                "workspace_id",
                "conversation_id",
                "waiter_id",
            ],
        },
    },
    "a2ui_actions": {
        "model": SqlA2uiAction,
        "columns": [
            ("workspace_id", "BIGINT", False),
            ("conversation_id", "BINARY(16)", False),
            ("action_id", "BINARY(16)", False),
            ("instance_id", "BINARY(16)", False),
            ("revision", "INTEGER", False),
            # Compared exactly: MySQL's default collation would conflate `go` and `Go`.
            ("component_id", "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin", False),
            ("name", "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin", False),
            ("payload", "VARBINARY(16383)", False),
            ("field_labels", "VARBINARY(8192)", False),
            ("submitted_by", "VARCHAR(128)", True),
            ("status", "SMALLINT", False),
            ("delivery", "SMALLINT", False),
            ("may_duplicate", "BOOL", False),
            ("failed_deliveries", "INTEGER", False),
            ("claim_expires_at", "BIGINT", True),
            ("lease", "INTEGER", False),
            ("waiter_id", "BINARY(16)", True),
            ("action_cursor", "INTEGER", False),
            ("created_at", "BIGINT", False),
            ("delivered_at", "BIGINT", True),
        ],
        "primary_key": ["workspace_id", "conversation_id", "action_id"],
        "indexes": {
            "ix_a2ui_actions_instance": [
                "workspace_id",
                "conversation_id",
                "instance_id",
                "revision",
                "component_id",
                "action_id",
            ],
            "ix_a2ui_actions_due": [
                "claim_expires_at",
                "workspace_id",
                "conversation_id",
                "action_id",
            ],
        },
    },
}


@pytest.fixture(params=["migration", "metadata"])
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or just the two tables from ORM metadata."""
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    if request.param == "metadata":
        engine = sa.create_engine(uri)
        for spec in _TABLES.values():
            spec["model"].__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.mark.parametrize("table", _TABLES)
def test_columns_keys_and_indexes(db_engine: Engine, table: str) -> None:
    spec = _TABLES[table]
    inspector = sa.inspect(db_engine)
    columns = inspector.get_columns(table)
    assert [(column["name"], column["nullable"]) for column in columns] == [
        (name, nullable) for name, _, nullable in spec["columns"]
    ]
    assert all(column["default"] is None for column in columns)
    assert inspector.get_pk_constraint(table)["constrained_columns"] == spec["primary_key"]
    indexes = inspector.get_indexes(table)
    assert {index["name"]: index["column_names"] for index in indexes} == spec["indexes"]
    assert not any(index["unique"] for index in indexes)
    assert inspector.get_foreign_keys(table) == []


@pytest.mark.parametrize("table", _TABLES)
def test_mysql_types_match_between_migration_and_metadata(table: str) -> None:
    spec = _TABLES[table]
    dialect = mysql.dialect()
    create = _offline_sql("mysql", _MIGRATION.upgrade).split(f"CREATE TABLE {table} (")[1]
    create = create.split(");")[0]

    assert [
        (column.name, column.type.compile(dialect=dialect), column.nullable)
        for column in spec["model"].__table__.columns
    ] == spec["columns"]
    for name, mysql_type, nullable in spec["columns"]:
        assert f"    {name} {mysql_type}{'' if nullable else ' NOT NULL'}," in create, name


@pytest.mark.parametrize("table", _TABLES)
def test_a_full_row_fits_the_mysql_row_limit(table: str) -> None:
    assert full_row_bytes(_TABLES[table]["columns"]) < 65_535


def _checks(engine: Engine, table: str) -> set[tuple[str, str]]:
    return {
        (check["name"], " ".join(check["sqltext"].split()))
        for check in sa.inspect(engine).get_check_constraints(table)
    }


@pytest.mark.parametrize("table", _TABLES)
def test_sqlite_bounds_match_between_migration_and_metadata(tmp_path: Path, table: str) -> None:
    migrated = get_or_create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    created = sa.create_engine(f"sqlite:///{tmp_path / 'created.db'}")
    _TABLES[table]["model"].__table__.create(created)
    try:
        checks = _checks(migrated, table)
        assert checks and checks == _checks(created, table)
    finally:
        created.dispose()
        migrated.dispose()
        clear_engine_cache()


@pytest.fixture()
def database(scratch_database_uri: str) -> Iterator[_Database]:
    """A database at the revision this migration starts from."""
    db = _Database(scratch_database_uri)
    try:
        db.start_at((_PARENT,))
        yield db
    finally:
        db.engine.dispose()


def _assert_tables_match_the_spec(database: _Database) -> None:
    inspector = sa.inspect(database.engine)
    for table, spec in _TABLES.items():
        assert [column["name"] for column in inspector.get_columns(table)] == [
            name for name, _, _ in spec["columns"]
        ]
        assert {
            index["name"]: index["column_names"] for index in inspector.get_indexes(table)
        } == spec["indexes"]


def test_the_downgrade_drops_only_the_new_tables_and_the_upgrade_restores_them(
    database: _Database,
) -> None:
    before = database.tables()
    assert not set(_TABLES) & before

    database.migrate(command.upgrade, _MIGRATION.revision)
    assert database.tables() == before | set(_TABLES)
    _assert_tables_match_the_spec(database)
    database.migrate(command.downgrade, _PARENT)
    assert database.tables() == before


@pytest.mark.parametrize("interrupted_after", ["the waiters table", "the whole upgrade"])
def test_an_interrupted_upgrade_runs_again_to_the_same_schema(
    database: _Database, interrupted_after: str
) -> None:
    """MySQL commits each DDL statement, so a stopped upgrade leaves work done but unstamped."""
    partial = (
        _MIGRATION._create_waiters
        if interrupted_after == "the waiters table"
        else _MIGRATION.upgrade
    )
    with database.engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        partial()

    database.migrate(command.upgrade, _MIGRATION.revision)

    _assert_tables_match_the_spec(database)


def _revision(database: _Database) -> str:
    with database.engine.connect() as conn:
        return conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()


def test_mysql_resumes_an_upgrade_stopped_after_a_committed_table(database: _Database) -> None:
    if database.engine.dialect.name != "mysql":
        pytest.skip("requires OMNIGENT_TEST_DB_URI pointing to MySQL")

    def interrupt(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().startswith("CREATE TABLE a2ui_waiters"):
            raise RuntimeError("injected interruption after a committed table")

    sa.event.listen(database.engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected interruption"):
            database.migrate(command.upgrade, _MIGRATION.revision)
    finally:
        sa.event.remove(database.engine, "after_cursor_execute", interrupt)
    # MySQL committed the table, but not the revision.
    assert "a2ui_waiters" in database.tables() and _revision(database) == _PARENT

    database.migrate(command.upgrade, _MIGRATION.revision)

    assert _revision(database) == _MIGRATION.revision
    _assert_tables_match_the_spec(database)


def test_a_refused_downgrade_through_the_registry_keeps_the_ledger(database: _Database) -> None:
    """The registry downgrade refuses while A2UI items remain; this one must not have run first."""
    database.migrate(command.upgrade, _MIGRATION.revision)
    database.insert_item(b"\x03" * 16, 12)
    database.insert_ledger_rows(b"\x01" * 16)
    tables = database.tables()

    with pytest.raises(RuntimeError, match="type >= 12"):
        database.migrate(command.downgrade, _REGISTRY_PARENTS[0])

    assert database.tables() == tables
    assert database.count("a2ui_waiters") == database.count("a2ui_actions") == 1
    assert _revision(database) == _MIGRATION.revision
