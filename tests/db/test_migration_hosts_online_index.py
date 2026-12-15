"""The online host-list index migration adds only a reversible index to existing hosts."""

from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_INDEX = "ix_hosts_user_status_updated"


def test_online_index_preserves_rows_and_serves_the_online_page() -> None:
    migration = import_module(
        "omnigent.db.migrations.versions.hh2a7c4e9f13_index_hosts_by_user_status_updated"
    )
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(
            sa.text(
                "CREATE TABLE hosts (workspace_id INTEGER, host_id BLOB, user_id VARCHAR(128), "
                "status SMALLINT, updated_at INTEGER, deleted_at BIGINT, "
                "PRIMARY KEY (workspace_id, host_id))"
            )
        )
        connection.execute(sa.text("INSERT INTO hosts VALUES (0, X'01', 'alice', 1, 100, NULL)"))
        migration.upgrade()
        migration.upgrade()  # DDL may commit before the revision stamp on an interrupted upgrade.
        indexes = sa.inspect(connection).get_indexes("hosts")
        assert indexes == [
            {
                "name": _INDEX,
                "column_names": ["workspace_id", "user_id", "status", "updated_at", "host_id"],
                "unique": 0,
                "dialect_options": {},
            }
        ]
        plan = connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT host_id FROM hosts WHERE workspace_id = 0 "
            "AND user_id = 'alice' AND status = 1 AND updated_at >= 50 AND deleted_at IS NULL "
            "ORDER BY updated_at DESC, host_id DESC LIMIT 101"
        ).all()
        assert f"USING INDEX {_INDEX}" in str(plan), plan
        assert "TEMP B-TREE" not in str(plan), plan
        migration.downgrade()
        assert sa.inspect(connection).get_indexes("hosts") == []
        assert connection.execute(sa.text("SELECT count(*) FROM hosts")).scalar() == 1
    engine.dispose()
