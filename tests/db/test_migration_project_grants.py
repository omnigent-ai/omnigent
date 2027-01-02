"""Shared grant schema keys and empty-database migration/bootstrap parity."""

from __future__ import annotations

import importlib
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from omnigent.db.db_models import SqlProjectGrant, SqlProjectGrantEvent
from omnigent.db.utils import _build_alembic_config

_PREVIOUS = "9c27d4e8b6a1"
_REVISION = "7f6a93c2d810"
_MODELS = (SqlProjectGrant, SqlProjectGrantEvent)
_PRIMARY_KEYS = {
    "project_grants": ["workspace_id", "project_id", "grant_id_digest"],
    "project_grant_events": [
        "workspace_id",
        "project_id",
        "grant_id_digest",
        "operation_id_digest",
    ],
}
_SEQUENCE_INDEX = (
    "uq_project_grant_events_sequence",
    ("workspace_id", "project_id", "grant_id_digest", "sequence"),
    True,
)
_COLUMNS = {
    "project_grants": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("grant_id_digest", "BINARY(32)", False),
        ("grant_kind", "SMALLINT", False),
        ("revision", "BIGINT", False),
        ("status", "SMALLINT", False),
        ("generation", "BIGINT", False),
        ("pending_operation_id_digest", "BINARY(32)", True),
        ("payload", "VARBINARY(16383)", False),
    ],
    "project_grant_events": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("grant_id_digest", "BINARY(32)", False),
        ("operation_id_digest", "BINARY(32)", False),
        ("sequence", "BIGINT", False),
        ("payload", "VARBINARY(16383)", False),
    ],
}


def _schema(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    return {
        table: {
            "columns": [
                (column["name"], str(column["type"]), column["nullable"], column["default"])
                for column in inspector.get_columns(table)
            ],
            "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
            "indexes": sorted(
                (index["name"], tuple(index["column_names"]), bool(index["unique"]))
                for index in inspector.get_indexes(table)
            ),
            "foreign_keys": inspector.get_foreign_keys(table),
            "checks": sorted(
                (check["name"], " ".join(check["sqltext"].split()))
                for check in inspector.get_check_constraints(table)
            ),
        }
        for table in inspector.get_table_names()
    }


def test_empty_database_upgrade_downgrade_and_bootstrap_schema(tmp_path: Path) -> None:
    """The chain and bootstrap agree; downgrade only undoes empty grant tables."""
    uri = f"sqlite:///{tmp_path / 'grants.db'}"
    engine = sa.create_engine(uri)
    bootstrap = sa.create_engine(f"sqlite:///{tmp_path / 'bootstrap.db'}")
    config = _build_alembic_config(uri)

    def migrate(target: str, *, downgrade: bool = False) -> None:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            (command.downgrade if downgrade else command.upgrade)(config, target)

    try:
        migrate(_PREVIOUS)
        before = _schema(engine)
        migrate("head")
        after = _schema(engine)
        assert set(after) - set(before) == set(_PRIMARY_KEYS)
        assert {name: shape for name, shape in after.items() if name in before} == before
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _REVISION
            )

        for model in _MODELS:
            model.__table__.create(bootstrap)
        assert _schema(bootstrap) == {name: after[name] for name in _PRIMARY_KEYS}
        for table, primary_key in _PRIMARY_KEYS.items():
            shape = after[table]
            assert shape["primary_key"] == primary_key
            assert shape["indexes"] == (
                [_SEQUENCE_INDEX] if table == "project_grant_events" else []
            )
            assert shape["foreign_keys"] == []
            assert [(name, nullable) for name, _, nullable, _ in shape["columns"]] == [
                (name, nullable) for name, _, nullable in _COLUMNS[table]
            ]
            assert all(default is None for _, _, _, default in shape["columns"])

        migrate(_PREVIOUS, downgrade=True)
        assert _schema(engine) == before
        # A committed first table can precede an interrupted upgrade.
        SqlProjectGrant.__table__.create(engine)
        grants = sa.Table("project_grants", sa.MetaData(), autoload_with=engine)
        grant_row = {
            "workspace_id": 1,
            "project_id": b"p" * 16,
            "grant_id_digest": b"g" * 32,
            "grant_kind": 1,
            "revision": 1,
            "status": 1,
            "generation": 1,
            "pending_operation_id_digest": None,
            "payload": b"x" * 16_383,
        }
        with engine.begin() as connection:
            connection.execute(grants.insert(), grant_row)
        migrate(_REVISION)
        assert _schema(engine) == after
        # A grant without events must still protect the events table and its index.
        with pytest.raises(RuntimeError, match="Grant tables must be empty before downgrade"):
            migrate(_PREVIOUS, downgrade=True)
        assert _schema(engine) == after
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row

        # Index recovery tests rewind only the stamp, then their fixture restores head.
        with engine.begin() as connection:
            connection.execute(sa.text("UPDATE alembic_version SET version_num = '46dcd45ae38a'"))
        migrate("c4e8a136d702")
        migrate("head")
        assert _schema(engine) == after
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row

        events = sa.Table("project_grant_events", sa.MetaData(), autoload_with=engine)
        event_row = {
            "workspace_id": 1,
            "project_id": b"p" * 16,
            "grant_id_digest": b"g" * 32,
            "operation_id_digest": b"o" * 32,
            "sequence": 1,
            "payload": b"x" * 16_383,
        }
        with engine.begin() as connection:
            connection.execute(events.insert(), event_row)
        for override in ({"sequence": 2}, {"operation_id_digest": b"n" * 32}):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                connection.execute(events.insert(), event_row | override)
        for table, row, distinct in (
            (grants, grant_row, {"grant_id_digest": b"h" * 32}),
            (events, event_row, {"operation_id_digest": b"n" * 32, "sequence": 2}),
        ):
            with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                connection.execute(table.insert(), row | distinct | {"payload": b"x" * 16_384})

        sequence_index = next(
            index for index in events.indexes if index.name == _SEQUENCE_INDEX[0]
        )
        sequence_index.drop(engine)
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _PREVIOUS},
            )
        migrate("head")
        assert _schema(engine) == after
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row
            assert connection.execute(sa.select(events)).mappings().one() == event_row
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _REVISION
            )

        sequence_index.drop(engine)
        conflicting_index = sa.Index(
            _SEQUENCE_INDEX[0],
            *(events.c[name] for name in _SEQUENCE_INDEX[1]),
            unique=True,
            sqlite_where=sa.text("sequence > 1"),
        )
        conflicting_index.create(engine)
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _PREVIOUS},
            )
        conflicting = _schema(engine)
        with pytest.raises(
            RuntimeError, match="uq_project_grant_events_sequence has a conflicting definition"
        ):
            migrate("head")
        assert _schema(engine) == conflicting
        conflicting_index.drop(engine)
        sequence_index.create(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE project_grants ADD COLUMN unexpected INTEGER")
        conflicting = _schema(engine)
        with pytest.raises(RuntimeError, match="project_grants has conflicting columns"):
            migrate("head")
        assert _schema(engine) == conflicting
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row
            assert connection.execute(sa.select(events)).mappings().one() == event_row

    finally:
        bootstrap.dispose()
        engine.dispose()


def test_replay_accepts_only_the_sequence_index_unique_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MySQL reports a UNIQUE index through both index and constraint reflection."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'reflection.db'}")
    for model in _MODELS:
        model.__table__.create(engine)
    before = _schema(engine)
    own_constraint = {
        "name": _SEQUENCE_INDEX[0],
        "column_names": list(_SEQUENCE_INDEX[1]),
        "duplicates_index": _SEQUENCE_INDEX[0],
    }
    reflected = {"project_grant_events": [own_constraint]}
    get_unique_constraints = engine.dialect.get_unique_constraints

    def reflect_unique(connection, table_name, schema=None, **kwargs):
        if table_name in reflected:
            return reflected[table_name]
        return get_unique_constraints(connection, table_name, schema=schema, **kwargs)

    def replay() -> None:
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

    try:
        monkeypatch.setattr(engine.dialect, "get_unique_constraints", reflect_unique)
        replay()
        assert _schema(engine) == before
        for constraints in (
            [own_constraint | {"column_names": list(reversed(_SEQUENCE_INDEX[1]))}],
            [own_constraint, {"name": "unrelated", "column_names": ["sequence"]}],
        ):
            reflected["project_grant_events"] = constraints
            with pytest.raises(
                RuntimeError, match="project_grant_events has conflicting constraints"
            ):
                replay()
            assert _schema(engine) == before
        reflected["project_grant_events"] = [own_constraint]
        reflected["project_grants"] = [
            own_constraint | {"column_names": _PRIMARY_KEYS["project_grants"]}
        ]
        with pytest.raises(RuntimeError, match="project_grants has conflicting constraints"):
            replay()
        assert _schema(engine) == before
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "dialect",
    [mysql.dialect(), postgresql.dialect()],
    ids=["mysql", "postgresql"],
)
def test_portable_migration_ddl_matches_bootstrap(dialect: sa.Dialect) -> None:
    """Digest keys are fixed BINARY(32) on MySQL, payloads bounded VARBINARY."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.7f6a93c2d810_add_project_grant_tables"
    )
    output = StringIO()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
    expected = []
    for model in _MODELS:
        table = model.__table__
        expected.append(str(CreateTable(table).compile(dialect=dialect)).strip() + ";")
        expected.extend(
            str(CreateIndex(index).compile(dialect=dialect)) + ";" for index in table.indexes
        )
        assert [
            (column.name, column.type.compile(dialect=mysql.dialect()), column.nullable)
            for column in table.columns
        ] == _COLUMNS[table.name]
    assert " ".join(output.getvalue().split()) == " ".join(" ".join(expected).split())
