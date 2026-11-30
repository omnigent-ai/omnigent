"""The additive recovery schema matches fresh databases and can be removed independently."""

from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from omnigent.db.db_models import OmnigentBase, SqlLoopOperation


@pytest.mark.parametrize("schema", ["migration", "metadata"])
def test_loop_operation_schema(schema: str, monkeypatch: pytest.MonkeyPatch) -> None:
    migration = import_module("omnigent.db.migrations.versions.67de90ab412c_add_loop_operations")
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            monkeypatch.setattr(
                migration, "op", Operations(MigrationContext.configure(connection))
            )
            if schema == "migration":
                migration.upgrade()
            else:
                SqlLoopOperation.__table__.create(connection)
            inspector = sa.inspect(connection)
            columns = {
                column["name"]: column for column in inspector.get_columns("loop_operations")
            }
            assert set(columns) == set(SqlLoopOperation.__table__.columns.keys())
            assert inspector.get_pk_constraint("loop_operations")["constrained_columns"] == [
                "workspace_id",
                "id",
            ]
            indexes = {index["name"]: index for index in inspector.get_indexes("loop_operations")}
            assert indexes["uq_loop_operations_request"]["unique"]
            assert indexes["uq_loop_operations_request"]["column_names"] == [
                "workspace_id",
                "request_id",
            ]
            assert indexes["ix_loop_operations_due"]["column_names"] == [
                "phase",
                "next_attempt_at",
                "workspace_id",
                "id",
            ]
            assert inspector.get_foreign_keys("loop_operations") == []
            assert SqlLoopOperation.metadata is OmnigentBase.metadata
            assert isinstance(columns["deadline"]["type"], sa.BigInteger)
            assert columns["marker"]["type"].length == 512
            migration.downgrade()
            assert "loop_operations" not in sa.inspect(connection).get_table_names()
    finally:
        engine.dispose()
