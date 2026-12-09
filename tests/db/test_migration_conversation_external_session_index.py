"""The external session lookup adds only a reversible index to existing metadata."""

from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_external_session_index_preserves_rows_and_serves_lookup() -> None:
    migration = import_module(
        "omnigent.db.migrations.versions.oe1a2b3c4d5f_index_conversations_by_external_session"
    )
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(
            sa.text(
                "CREATE TABLE omnigent_conversation_metadata (workspace_id INTEGER, id BLOB, "
                "external_session_id VARCHAR(128), PRIMARY KEY (workspace_id, id))"
            )
        )
        connection.execute(
            sa.text("INSERT INTO omnigent_conversation_metadata VALUES (0, X'01', 'sid')")
        )
        migration.upgrade()
        migration.upgrade()  # DDL may commit before the revision stamp on an interrupted upgrade.
        indexes = sa.inspect(connection).get_indexes("omnigent_conversation_metadata")
        assert indexes == [
            {
                "name": "ix_conversation_metadata_external_session_id",
                "column_names": ["workspace_id", "external_session_id", "id"],
                "unique": 0,
                "dialect_options": {},
            }
        ]
        plan = connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT id FROM omnigent_conversation_metadata "
            "WHERE workspace_id = 0 AND external_session_id = 'sid'"
        ).all()
        assert "COVERING INDEX ix_conversation_metadata_external_session_id" in str(plan)
        migration.downgrade()
        assert sa.inspect(connection).get_indexes("omnigent_conversation_metadata") == []
        assert (
            connection.execute(
                sa.text("SELECT count(*) FROM omnigent_conversation_metadata")
            ).scalar()
            == 1
        )
    engine.dispose()
