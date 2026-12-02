"""Bounded launch ledger DDL and recovery from partially committed table creation."""

from __future__ import annotations

import io
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from omnigent.db.db_models import OmnigentBase

_MODULE = "omnigent.db.migrations.versions.bd032f7c91e4_add_launch_pricing_ledger"
_TABLES = (
    "omnigent_launch_pricing_admissions",
    "omnigent_launch_pricing_contexts",
    "omnigent_launch_usage_receipts",
)


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql", "mysql"])
def test_ledger_ddl_uses_bounded_columns_and_owner_keys(
    dialect: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    migration = import_module(_MODULE)
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    monkeypatch.setattr(migration.context, "is_offline_mode", lambda: True)
    with Operations.context(context):
        migration.upgrade()
    ddl = output.getvalue()
    assert all(f"CREATE TABLE {name}" in ddl for name in _TABLES)
    assert "FOREIGN KEY" not in ddl and " DEFAULT " not in ddl
    assert "PRIMARY KEY (workspace_id, conversation_id" in ddl
    assert "ix_launch_pricing_cleanup" in ddl
    if dialect == "mysql":
        assert "checkpoint VARBINARY(8192)" in ddl
        assert "identity_digest VARBINARY(32)" in ddl
        assert "BLOB" not in ddl


@pytest.mark.parametrize("partial", ["first-table", "missing-index"])
def test_ledger_upgrade_recovers_matching_partial_ddl(
    partial: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    migration = import_module(_MODULE)
    engine = sa.create_engine("sqlite://")
    monkeypatch.setattr(migration.context, "is_offline_mode", lambda: False)
    try:
        with engine.begin() as connection:
            tables = [OmnigentBase.metadata.tables[name] for name in _TABLES]
            if partial == "first-table":
                tables[0].create(connection)
            else:
                for table in tables:
                    table.create(connection)
                connection.execute(sa.text("DROP INDEX ix_launch_pricing_cleanup"))
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
        inspector = sa.inspect(engine)
        assert set(inspector.get_table_names()) == set(_TABLES)
        indexes = {index["name"]: index for index in inspector.get_indexes(_TABLES[1])}
        assert indexes["ix_launch_pricing_cleanup"]["column_names"] == [
            "cleanup_at",
            "workspace_id",
            "conversation_id",
            "id",
        ]
        for expected in tables:
            reflected = sa.Table(expected.name, sa.MetaData(), autoload_with=engine)
            assert [column.name for column in reflected.primary_key] == [
                column.name for column in expected.primary_key
            ]
            assert [(column.name, column.nullable) for column in reflected.c] == [
                (column.name, column.nullable) for column in expected.c
            ]
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
        assert sa.inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_ledger_rejects_an_incompatible_existing_table_before_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = import_module(_MODULE)
    engine = sa.create_engine("sqlite://")
    table = OmnigentBase.metadata.tables[_TABLES[0]].to_metadata(sa.MetaData())
    table.c.runner_id.nullable = True
    monkeypatch.setattr(migration.context, "is_offline_mode", lambda: False)
    try:
        with engine.begin() as connection:
            table.create(connection)
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                with pytest.raises(RuntimeError, match="runner_id has an incompatible schema"):
                    migration.upgrade()
        assert sa.inspect(engine).get_table_names() == [_TABLES[0]]
        assert next(
            column
            for column in sa.inspect(engine).get_columns(_TABLES[0])
            if column["name"] == "runner_id"
        )["nullable"]
    finally:
        engine.dispose()
