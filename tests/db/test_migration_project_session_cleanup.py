"""Cleanup intent migration stays aligned with the SQLAlchemy table projection."""

from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from omnigent.db.db_models import SqlProjectSessionCleanupIntent


def test_cleanup_intent_migration_matches_model_projection() -> None:
    migration = import_module(
        "omnigent.db.migrations.versions.f8b7d6a5c4e3_add_project_session_cleanup_intents"
    )
    engine = sa.create_engine("sqlite://")

    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

    inspector = sa.inspect(engine)
    migrated_columns = {
        column["name"] for column in inspector.get_columns("project_session_cleanup_intents")
    }
    model_columns = set(SqlProjectSessionCleanupIntent.__table__.columns.keys())
    migrated_indexes = {
        index["name"]: index["column_names"]
        for index in inspector.get_indexes("project_session_cleanup_intents")
    }
    model_indexes = {
        index.name: [column.name for column in index.columns]
        for index in SqlProjectSessionCleanupIntent.__table__.indexes
    }

    assert migrated_columns == model_columns
    assert migrated_indexes == model_indexes

    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
    assert "project_session_cleanup_intents" not in sa.inspect(engine).get_table_names()
