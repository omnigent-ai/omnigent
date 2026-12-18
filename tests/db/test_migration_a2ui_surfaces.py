"""The A2UI registry migration (a21c0e5f7a01) and the models it must match.

Each table is checked on both schema paths, the migration and the ORM metadata:
columns, keys, indexes and SQLite-family bounds, plus the MySQL DDL the
migration emits. The migration's change to ``conversation_items`` is checked
against the schema it starts from: only the type CHECK goes, and the downgrade
puts it back.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from importlib import import_module
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from packaging.version import Version
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from omnigent.db.cockroachdb import _crdb_server_version
from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlA2uiSessionHead,
    SqlA2uiSurface,
)
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_MIGRATION = import_module("omnigent.db.migrations.versions.a21c0e5f7a01_add_a2ui_surfaces")
_DOWN_REVISION = _MIGRATION.down_revision
_PARENTS: tuple[str, ...] = (
    (_DOWN_REVISION,) if isinstance(_DOWN_REVISION, str) else tuple(_DOWN_REVISION or ())
)
_ITEMS = "conversation_items"
# The next migration adds the action ledger, which the rollback purge also clears.
_LEDGER_REVISION = "a21c0e5f7a02"
_LEDGER_TABLES = ("a2ui_waiters", "a2ui_actions")
_ITEM_TYPE_CHECK = "ck_conversation_items_type"
# The a2ui_surface_mutation item type code.
_A2UI_ITEM_CODE = 12
# Per table: its model, columns in order as (name, MySQL type, nullable), primary
# key and indexes.
_TABLES: dict[str, dict[str, Any]] = {
    "a2ui_surfaces": {
        "model": SqlA2uiSurface,
        "columns": [
            ("workspace_id", "BIGINT", False),
            ("conversation_id", "BINARY(16)", False),
            ("instance_id", "BINARY(16)", False),
            ("surface_id", "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin", False),
            ("status", "SMALLINT", False),
            ("revision", "INTEGER", False),
            ("committed_revision", "INTEGER", False),
            ("producer_kind", "SMALLINT", False),
            ("producer_name", "VARCHAR(128)", False),
            ("title", "VARBINARY(1024)", False),
            ("anchor_item_id", "BINARY(16)", True),
            ("state", "VARBINARY(16383)", False),
            ("committed_state", "VARBINARY(16383)", True),
            ("op_ids", "VARBINARY(16383)", False),
            ("pending_since", "BIGINT", True),
            ("created_at", "BIGINT", False),
            ("closed_at", "BIGINT", True),
        ],
        "primary_key": ["workspace_id", "conversation_id", "instance_id"],
        "indexes": {
            "ix_a2ui_surfaces_status": [
                "workspace_id",
                "conversation_id",
                "status",
                "closed_at",
                "instance_id",
            ]
        },
    },
    "a2ui_session_heads": {
        "model": SqlA2uiSessionHead,
        "columns": [
            ("workspace_id", "BIGINT", False),
            ("conversation_id", "BINARY(16)", False),
            ("created_at", "BIGINT", False),
            ("recent_mutation_times", "VARBINARY(2048)", False),
        ],
        "primary_key": ["workspace_id", "conversation_id"],
        "indexes": {},
    },
}


@pytest.fixture(params=["migration", "metadata"])
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or just the tables from ORM metadata."""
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


def _offline_mysql(step: Any) -> str:
    return _offline_sql("mysql", step)


def _offline_sql(dialect: str, step: Any) -> str:
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        step()
    return output.getvalue()


@pytest.mark.parametrize("table", _TABLES)
def test_mysql_types_match_between_migration_and_metadata(table: str) -> None:
    spec = _TABLES[table]
    dialect = mysql.dialect()
    create = _offline_mysql(_MIGRATION.upgrade).split(f"CREATE TABLE {table} (")[1]
    create = create.split(");")[0]

    assert [
        (column.name, column.type.compile(dialect=dialect), column.nullable)
        for column in spec["model"].__table__.columns
    ] == spec["columns"]
    for name, mysql_type, nullable in spec["columns"]:
        assert f"    {name} {mysql_type}{'' if nullable else ' NOT NULL'}," in create, name


# Bytes a full value of each MySQL column type takes in a row: its length prefix
# included, four bytes per utf8mb4 character.
_MYSQL_FULL_BYTES = {
    r"BIGINT": lambda: 8,
    r"INTEGER": lambda: 4,
    r"SMALLINT": lambda: 2,
    r"BOOL": lambda: 1,
    r"BINARY\((\d+)\)": lambda n: int(n),
    r"VARBINARY\((\d+)\)": lambda n: int(n) + 2,
    r"VARCHAR\((\d+)\).*": lambda n: 4 * int(n) + 2,
}


def full_row_bytes(columns: list[tuple[str, str, bool]]) -> int:
    """Bytes a row of full values takes on MySQL, for ``(name, MySQL type, nullable)``."""

    def full_bytes(mysql_type: str) -> int:
        for pattern, size in _MYSQL_FULL_BYTES.items():
            if match := re.fullmatch(pattern, mysql_type):
                return size(*match.groups())
        raise AssertionError(f"no size for {mysql_type}")

    return sum(full_bytes(mysql_type) for _, mysql_type, _ in columns)


@pytest.mark.parametrize("table", _TABLES)
def test_a_full_row_fits_the_mysql_row_limit(table: str) -> None:
    assert full_row_bytes(_TABLES[table]["columns"]) < 65_535


def test_mysql_upgrade_drops_the_item_type_check() -> None:
    upgrade_sql = _offline_mysql(_MIGRATION.upgrade)

    assert f"ALTER TABLE {_ITEMS} DROP CHECK {_ITEM_TYPE_CHECK}" in upgrade_sql


def test_postgresql_drops_the_item_type_check_without_reflecting_it() -> None:
    upgrade_sql = _offline_sql("postgresql", _MIGRATION.upgrade)

    assert f"ALTER TABLE {_ITEMS} DROP CONSTRAINT IF EXISTS {_ITEM_TYPE_CHECK}" in upgrade_sql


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


def test_the_model_and_the_migration_agree_on_the_item_checks(tmp_path: Path) -> None:
    migrated = get_or_create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    created = sa.create_engine(f"sqlite:///{tmp_path / 'created.db'}")
    try:
        ConversationBase.metadata.create_all(created)
        checks = _checks(created, _ITEMS)
        assert checks == _checks(migrated, _ITEMS)
        assert _ITEM_TYPE_CHECK not in {name for name, _ in checks}
    finally:
        created.dispose()
        migrated.dispose()
        clear_engine_cache()


class _Database:
    """A scratch database, on the lane's engine, driven through the migrations step by step."""

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self.engine = sa.create_engine(uri)
        self.config = _build_alembic_config(uri)

    def start_at(self, parents: tuple[str, ...]) -> None:
        """Bring the empty database to ``parents``, the revisions this migration follows."""
        if self.engine.dialect.name != "cockroachdb":
            for parent in parents:
                self.migrate(command.upgrade, parent)
            return
        # Migrating one revision at a time is slow on CockroachDB; as
        # dispatch_migration_engine does, build the head schema at once, then step down.
        if _crdb_server_version(self.engine) >= Version("24.1"):
            with self.engine.connect().execution_options(isolation_level="SERIALIZABLE") as conn:
                conn.execute(sa.text("SET autocommit_before_ddl = false"))
                conn.commit()
                with conn.begin():
                    OmnigentBase.metadata.create_all(bind=conn)
                    ConversationBase.metadata.create_all(bind=conn)
        command.stamp(self.config, "head")
        self.engine.dispose()
        self.engine = get_or_create_engine(self.uri).execution_options(
            isolation_level="SERIALIZABLE"
        )
        command.downgrade(self.config, parents[0])

    def migrate(self, step: Any, target: str) -> None:
        with self.engine.begin() as conn:
            self.config.attributes["connection"] = conn
            step(self.config, target)

    def schema(self, table: str) -> dict[str, Any]:
        inspector = sa.inspect(self.engine)
        return {
            "columns": [
                (column["name"], str(column["type"]), column["nullable"])
                for column in inspector.get_columns(table)
            ],
            "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
            "indexes": sorted(
                (index["name"], tuple(index["column_names"]), index["unique"])
                for index in inspector.get_indexes(table)
            ),
            "uniques": inspector.get_unique_constraints(table),
            "checks": _checks(self.engine, table),
        }

    def insert_item(
        self, item_id: bytes, item_type: int, conversation_id: bytes = b"\x01" * 16
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO conversation_items (workspace_id, conversation_id, id,"
                    " response_id, created_at, status, position, type, data, search_text)"
                    " VALUES (0, :conv, :id, 'r', 1, 1, :position, :type, '{}', '')"
                ),
                {
                    "conv": conversation_id,
                    "id": item_id,
                    "position": item_id[0],
                    "type": item_type,
                },
            )

    def insert_surface(self, conversation_id: bytes, surface_id: str = "form") -> None:
        """A session's heads row and one live surface, as a render leaves them."""
        instance = bytes(16 - len(surface_id.encode())) + surface_id.encode()
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO a2ui_session_heads (workspace_id, conversation_id, created_at,"
                    " recent_mutation_times) VALUES (0, :conv, 1, :blob)"
                ).bindparams(sa.bindparam("blob", type_=sa.LargeBinary)),
                {"conv": conversation_id, "blob": b"\x00"},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO a2ui_surfaces (workspace_id, conversation_id, instance_id,"
                    " surface_id, status, revision, committed_revision, producer_kind,"
                    " producer_name, title, state, op_ids, created_at) VALUES (0, :conv,"
                    " :instance, :surface_id, 1, 1, 1, 1, 'agent', :blob, :blob, :blob, 1)"
                ).bindparams(sa.bindparam("blob", type_=sa.LargeBinary)),
                {
                    "conv": conversation_id,
                    "instance": instance,
                    "surface_id": surface_id,
                    "blob": b"\x00",
                },
            )

    def insert_ledger_rows(self, conversation_id: bytes) -> None:
        """One waiter and one action, as a wait=true render and a click leave them."""
        blob = sa.bindparam("blob", type_=sa.LargeBinary)
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO a2ui_waiters (workspace_id, conversation_id, waiter_id,"
                    " instance_ids, status, expires_at, created_at)"
                    " VALUES (0, :conv, :waiter, :blob, 2, 2, 1)"
                ).bindparams(blob),
                {"conv": conversation_id, "waiter": b"\x0a" * 16, "blob": b"\x00"},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO a2ui_actions (workspace_id, conversation_id, action_id,"
                    " instance_id, revision, component_id, name, payload, field_labels, status,"
                    " delivery,"
                    " may_duplicate, failed_deliveries, lease, waiter_id, action_cursor,"
                    " created_at)"
                    " VALUES (0, :conv, :action, :instance, 1, 'go', 'go', :blob, :blob, 2, 1,"
                    " :false, 0, 1, :waiter, 1, 1)"
                ).bindparams(blob),
                {
                    "conv": conversation_id,
                    "action": b"\x0b" * 16,
                    "instance": b"\x0c" * 16,
                    "waiter": b"\x0a" * 16,
                    "blob": b"\x00",
                    "false": False,
                },
            )

    def count(self, table: str) -> int:
        with self.engine.connect() as conn:
            return conn.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one()

    def item_types(self) -> list[int]:
        with self.engine.connect() as conn:
            return sorted(conn.execute(sa.text("SELECT type FROM conversation_items")).scalars())

    def tables(self) -> set[str]:
        return set(sa.inspect(self.engine).get_table_names())


@pytest.fixture()
def database(scratch_database_uri: str) -> Iterator[_Database]:
    """A database at the revisions this migration starts from."""
    db = _Database(scratch_database_uri)
    try:
        db.start_at(_PARENTS)
        yield db
    finally:
        db.engine.dispose()


def test_the_upgrade_changes_only_the_item_type_check(database: _Database) -> None:
    before = database.schema(_ITEMS)

    database.migrate(command.upgrade, _MIGRATION.revision)

    after = database.schema(_ITEMS)
    dropped = {check for check in before["checks"] if check[0] == _ITEM_TYPE_CHECK}
    assert dropped and after == {**before, "checks": before["checks"] - dropped}
    assert set(_TABLES) <= database.tables()
    database.insert_item(b"\x05" * 16, _A2UI_ITEM_CODE)
    assert database.item_types() == [_A2UI_ITEM_CODE]


def test_the_downgrade_restores_the_item_type_check(database: _Database) -> None:
    before = database.schema(_ITEMS)
    database.migrate(command.upgrade, _MIGRATION.revision)
    database.insert_item(b"\x02" * 16, 1)

    database.migrate(command.downgrade, _PARENTS[0])

    assert database.schema(_ITEMS) == before
    assert not set(_TABLES) & database.tables()
    assert database.item_types() == [1]
    with pytest.raises(IntegrityError):
        database.insert_item(b"\x04" * 16, _A2UI_ITEM_CODE)


@pytest.mark.parametrize("item_type", [_A2UI_ITEM_CODE, _A2UI_ITEM_CODE + 1])
def test_the_downgrade_refuses_while_a2ui_or_later_items_remain(
    database: _Database, item_type: int
) -> None:
    database.migrate(command.upgrade, _MIGRATION.revision)
    database.insert_item(b"\x03" * 16, item_type)

    with pytest.raises(RuntimeError, match="type >= 12"):
        database.migrate(command.downgrade, _PARENTS[0])

    assert set(_TABLES) <= database.tables()
    assert database.item_types() == [item_type]


def test_the_downgrade_needs_a_live_connection() -> None:
    with pytest.raises(RuntimeError, match="live connection"):
        _offline_mysql(_MIGRATION.downgrade)


def _run_unstamped(database: _Database, step: Any) -> None:
    """Run migration DDL without recording the revision, as an interrupted upgrade leaves it."""
    with database.engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        step()


@pytest.mark.parametrize(
    "interrupted_after",
    ["the check drop", "the whole upgrade"],
)
def test_an_interrupted_upgrade_runs_again_to_the_same_schema(
    database: _Database, interrupted_after: str
) -> None:
    step = (
        _MIGRATION._drop_item_type_check
        if interrupted_after == "the check drop"
        else _MIGRATION.upgrade
    )
    before = database.schema(_ITEMS)
    _run_unstamped(database, step)

    database.migrate(command.upgrade, _MIGRATION.revision)

    dropped = {check for check in before["checks"] if check[0] == _ITEM_TYPE_CHECK}
    assert database.schema(_ITEMS) == {**before, "checks": before["checks"] - dropped}
    assert set(_TABLES) <= database.tables()


# The table a SQLite-family batch rebuild copies conversation_items into.
_REBUILD_COPY = f"_alembic_tmp_{_ITEMS}"


def _rebuilds_the_item_table(database: _Database) -> None:
    if database.engine.dialect.name != "sqlite":
        pytest.skip("only SQLite and D1 rebuild conversation_items to change its CHECK")


def test_a_rebuild_stopped_before_its_drop_runs_again(database: _Database) -> None:
    _rebuilds_the_item_table(database)
    before = database.schema(_ITEMS)
    database.insert_item(b"\x02" * 16, 1)
    # D1 commits each statement, so a stopped rebuild leaves the copy it was filling.
    with database.engine.begin() as conn:
        conn.execute(sa.text(f"CREATE TABLE {_REBUILD_COPY} AS SELECT * FROM {_ITEMS} WHERE 0"))

    database.migrate(command.upgrade, _MIGRATION.revision)

    dropped = {check for check in before["checks"] if check[0] == _ITEM_TYPE_CHECK}
    assert database.schema(_ITEMS) == {**before, "checks": before["checks"] - dropped}
    assert _REBUILD_COPY not in database.tables() and database.item_types() == [1]


def test_a_rebuild_stopped_after_its_drop_is_left_for_recovery_by_hand(
    database: _Database,
) -> None:
    _rebuilds_the_item_table(database)
    with database.engine.begin() as conn:  # the copy is complete; the original is gone
        conn.execute(sa.text(f"ALTER TABLE {_ITEMS} RENAME TO {_REBUILD_COPY}"))

    with pytest.raises(RuntimeError, match=f"rename {_REBUILD_COPY} to {_ITEMS}"):
        database.migrate(command.upgrade, _MIGRATION.revision)

    assert _REBUILD_COPY in database.tables() and _ITEMS not in database.tables()


def test_the_documented_rollback_purge_clears_every_a2ui_row(database: _Database) -> None:
    # The rollback runs from the release's head, which adds the action ledger.
    database.migrate(command.upgrade, _LEDGER_REVISION)
    session = b"\x01" * 16  # the session insert_item writes to
    database.insert_item(b"\x02" * 16, 1)
    database.insert_item(b"\x03" * 16, _A2UI_ITEM_CODE)
    database.insert_surface(session)
    database.insert_ledger_rows(session)
    # A fork or side chat copies the items, but no registry rows and no heads row;
    # its ledger rows go with them.
    fork = b"\x05" * 16
    database.insert_item(b"\x04" * 16, _A2UI_ITEM_CODE, conversation_id=fork)
    database.insert_ledger_rows(fork)

    # The Rollback notes' loops: purge a few sessions at a time until none remain.
    queries = (_MIGRATION.ROLLBACK_SESSIONS, _MIGRATION.ROLLBACK_COPIED_SESSIONS)
    with database.engine.begin() as conn:
        for query in queries:
            while sessions := conn.execute(sa.text(query)).all():
                for workspace_id, conversation_id in sessions:
                    for statement in _MIGRATION.ROLLBACK_PURGE:
                        conn.execute(
                            sa.text(statement),
                            {"workspace_id": workspace_id, "conversation_id": conversation_id},
                        )

    assert database.item_types() == [1]
    assert all(database.count(table) == 0 for table in (*_TABLES, *_LEDGER_TABLES))
    for name in ("ROLLBACK_SESSIONS", "ROLLBACK_COPIED_SESSIONS", "ROLLBACK_PURGE"):
        assert name in _MIGRATION.__doc__
    database.migrate(command.downgrade, _PARENTS[0])
    assert not {*_TABLES, *_LEDGER_TABLES} & database.tables()


def test_surface_ids_that_differ_only_in_case_stay_distinct(database: _Database) -> None:
    database.migrate(command.upgrade, _MIGRATION.revision)
    database.insert_surface(b"\x01" * 16, "form")
    database.insert_surface(b"\x02" * 16, "Form")

    with database.engine.connect() as conn:
        matched = conn.execute(
            sa.text("SELECT COUNT(*) FROM a2ui_surfaces WHERE surface_id = 'form'")
        ).scalar_one()

    assert matched == 1


def test_mysql_resumes_an_upgrade_interrupted_after_the_check_drop(database: _Database) -> None:
    if database.engine.dialect.name != "mysql":
        pytest.skip("requires OMNIGENT_TEST_DB_URI pointing to MySQL")

    def interrupt(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        if statement.startswith(f"ALTER TABLE {_ITEMS} DROP CHECK"):
            raise RuntimeError("injected interruption after the CHECK drop")

    sa.event.listen(database.engine, "after_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="injected interruption"):
            database.migrate(command.upgrade, _MIGRATION.revision)
    finally:
        sa.event.remove(database.engine, "after_cursor_execute", interrupt)
    # MySQL committed the drop on its own; the revision wasn't stamped.
    assert _ITEM_TYPE_CHECK not in {name for name, _ in _checks(database.engine, _ITEMS)}
    assert not set(_TABLES) & database.tables()

    database.migrate(command.upgrade, _MIGRATION.revision)

    assert set(_TABLES) <= database.tables()
