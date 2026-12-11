"""The external session lookup adds only a reversible index to existing metadata."""

import os
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_REVISION = "oe1a2b3c4d5f"
_INDEX = "ix_conversation_metadata_external_session_id"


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
        "omnigent.db.migrations.versions.oe1a2b3c4d5f_index_conversations_by_external_session"
    )
    root = sa.make_url(os.environ["OMNIGENT_TEST_DB_URI"])
    name = f"oe1_recovery_{os.getpid()}"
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
                    "INSERT INTO omnigent_conversation_metadata (id, external_session_id) "
                    "VALUES (:id, 'sid')"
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
            assert _pg_index(conn, "other") is not None
            assert _pg_index(conn, "other")[1] is False, "another schema's index was touched"
            assert (
                conn.execute(
                    sa.text("SELECT count(*) FROM omnigent_conversation_metadata")
                ).scalar_one()
                == 1
            )
    finally:
        setup.dispose()
        clear_engine_cache()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
