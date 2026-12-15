"""The online host-list index migration adds only a reversible index to existing hosts."""

import os
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_REVISION = "hh2a7c4e9f13"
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


def _pg_index(conn: sa.Connection, schema: str) -> tuple[int, bool] | None:
    row = conn.execute(
        sa.text(
            "SELECT c.oid, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relname = :index AND n.nspname = :schema"
        ),
        {"index": _INDEX, "schema": schema},
    ).one_or_none()
    return None if row is None else (row.oid, row.indisvalid)


@pytest.mark.skipif(
    not os.environ.get("OMNIGENT_TEST_DB_URI", "").startswith("postgresql"),
    reason="needs PostgreSQL (OMNIGENT_TEST_DB_URI)",
)
def test_postgres_retry_keeps_valid_index_and_rebuilds_only_its_own_invalid_one() -> None:
    """An unstamped rerun keeps a valid index, rebuilds one a failed concurrent
    build left INVALID, and leaves a same-named index in another schema alone."""
    migration = import_module(
        "omnigent.db.migrations.versions.hh2a7c4e9f13_index_hosts_by_user_status_updated"
    )
    root = sa.make_url(os.environ["OMNIGENT_TEST_DB_URI"])
    name = f"hh2_recovery_{os.getpid()}"
    uri = root.set(database=name).render_as_string(hide_password=False)
    admin = sa.create_engine(root, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}"'))
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    setup = sa.create_engine(uri, isolation_level="AUTOCOMMIT")
    invalidate = "UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:i AS regclass)"
    unstamp = sa.text("UPDATE alembic_version SET version_num = :revision")
    try:
        with setup.connect() as conn:
            conn.execute(sa.text("CREATE SCHEMA other"))
            conn.execute(sa.text("CREATE TABLE other.t (x int)"))
            conn.execute(sa.text(f"CREATE INDEX {_INDEX} ON other.t (x)"))
            conn.execute(sa.text(invalidate), {"i": f"other.{_INDEX}"})
        command.upgrade(_build_alembic_config(uri), _REVISION)
        with setup.connect() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO hosts (workspace_id, host_id, user_id, name, status, "
                    "created_at, updated_at) VALUES (0, :id, 'alice', 'laptop', 1, 1, 1)"
                ),
                {"id": bytes.fromhex("1" * 32)},
            )
            built = _pg_index(conn, "public")
            assert built is not None and built[1] is True
            conn.execute(unstamp, {"revision": migration.down_revision})
        command.upgrade(_build_alembic_config(uri), _REVISION)
        with setup.connect() as conn:
            assert _pg_index(conn, "public") == built, "a valid index was rebuilt"
            conn.execute(sa.text(invalidate), {"i": f"public.{_INDEX}"})
            conn.execute(unstamp, {"revision": migration.down_revision})
        command.upgrade(_build_alembic_config(uri), _REVISION)
        with setup.connect() as conn:
            rebuilt = _pg_index(conn, "public")
            assert rebuilt is not None and rebuilt[1] is True
            assert rebuilt[0] != built[0], "the INVALID index was not rebuilt"
            other = _pg_index(conn, "other")
            assert other is not None and other[1] is False, "another schema's index was touched"
            assert conn.execute(sa.text("SELECT count(*) FROM hosts")).scalar_one() == 1
    finally:
        setup.dispose()
        clear_engine_cache()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
