"""Project cleanup intent migration matches the model and advances its ledger."""

from importlib import import_module
from io import StringIO
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import SqlProjectSessionCleanupIntent
from omnigent.db.utils import _build_alembic_config, get_or_create_engine

_TABLE = "project_session_cleanup_intents"
_DOWN_REVISION = "4ba762d9ce13"
_REVISION = "f8b7d6a5c4e3"
_COLUMN_COMMENTS = {
    "owner_user_id": "NULL when the project has no account owner.",
    "created_at": "Unix epoch seconds when cleanup was requested.",
    "available_at": "Unix epoch seconds when the intent may next be claimed.",
    "lease_token": "NULL when no worker holds the intent lease.",
}


def test_project_cleanup_intent_migration_matches_model_and_records_ledger(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'project-cleanup-intents.db'}"
    engine = get_or_create_engine(uri)
    config = _build_alembic_config(uri)

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _DOWN_REVISION)
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
            _DOWN_REVISION
        )
    assert _TABLE not in sa.inspect(engine).get_table_names()

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, _REVISION)
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == _REVISION

    engine.dispose()
    inspector = sa.inspect(engine)
    model = SqlProjectSessionCleanupIntent.__table__
    migrated_columns = {column["name"]: column for column in inspector.get_columns(_TABLE)}
    assert set(migrated_columns) == set(model.columns.keys())
    for name, model_column in model.columns.items():
        migrated_column = migrated_columns[name]
        assert migrated_column["nullable"] is model_column.nullable
        assert migrated_column["default"] is None
        assert migrated_column["type"].compile(
            dialect=engine.dialect
        ) == model_column.type.compile(dialect=engine.dialect)

    migrated_indexes = {
        index["name"]: index["column_names"] for index in inspector.get_indexes(_TABLE)
    }
    model_indexes = {
        index.name: [column.name for column in index.columns] for index in model.indexes
    }
    assert migrated_indexes == model_indexes
    migrated_checks = {check["sqltext"] for check in inspector.get_check_constraints(_TABLE)}
    model_checks = {
        str(constraint.sqltext)
        for constraint in model.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    assert migrated_checks == model_checks
    assert inspector.get_pk_constraint(_TABLE)["constrained_columns"] == [
        "workspace_id",
        "project_id",
        "host_id",
        "session_id",
    ]
    assert {name: model.columns[name].comment for name in _COLUMN_COMMENTS} == _COLUMN_COMMENTS
    assert model.columns["workspace_id"].server_default is None
    assert model.columns["available_at"].server_default is None

    migration = import_module(
        "omnigent.db.migrations.versions.f8b7d6a5c4e3_add_project_session_cleanup_intents"
    )
    output = StringIO()
    context = MigrationContext.configure(
        dialect=mysql.dialect(), opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
    migration_sql = output.getvalue()
    for comment in _COLUMN_COMMENTS.values():
        assert comment in migration_sql
    assert "DEFAULT 0" not in migration_sql

    row = {
        "workspace_id": 0,
        "project_id": "1" * 32,
        "host_id": "2" * 32,
        "session_id": "3" * 32,
        "owner_user_id": None,
        "created_at": 1,
        "available_at": 1,
        "lease_token": None,
    }
    with engine.begin() as connection:
        connection.execute(model.insert().values(**row))
        with pytest.raises(IntegrityError):
            connection.execute(
                model.insert().values(
                    **{
                        **row,
                        "project_id": "4" * 32,
                        "lease_token": "x" * 129,
                    }
                )
            )

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _DOWN_REVISION)
        assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == (
            _DOWN_REVISION
        )
    assert _TABLE not in sa.inspect(engine).get_table_names()
