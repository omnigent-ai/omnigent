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
from sqlalchemy.dialects import mysql, postgresql, sqlite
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
        migrate(_REVISION)
        assert _schema(engine) == after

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
            "payload": b'{"v":1}',
        }
        with engine.begin() as connection:
            connection.execute(grants.insert(), grant_row)
        # A grant without events must still protect the events table and its index.
        with pytest.raises(RuntimeError, match="Grant tables must be empty before downgrade"):
            migrate(_PREVIOUS, downgrade=True)
        assert _schema(engine) == after
        with engine.connect() as connection:
            assert connection.execute(sa.select(grants)).mappings().one() == grant_row
    finally:
        bootstrap.dispose()
        engine.dispose()


@pytest.mark.parametrize(
    "dialect",
    [mysql.dialect(), postgresql.dialect(), sqlite.dialect()],
    ids=["mysql", "postgresql", "sqlite"],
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
