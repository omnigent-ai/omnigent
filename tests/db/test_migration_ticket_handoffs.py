"""Pending-recipient schema, interrupted upgrades and data-preserving rollback."""

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import HeadMaintainer
from sqlalchemy.dialects import mysql

from omnigent.db.db_models import SqlProjectTicketHandoff
from omnigent.db.utils import _get_current_db_revision, get_or_create_engine
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "7a1d9c4e82b6"
_REVISION = "a61f4c9d2e83"
_TABLE = SqlProjectTicketHandoff.__table__


@pytest.mark.parametrize("failure_point", ["index", "stamp"])
def test_handoff_migration_recovers_and_preserves_recipient_state(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, failure_point: str
) -> None:
    engine = get_or_create_engine(db_uri)
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    # The compatibility downgrade retains the table; reconstruct its absent predecessor.
    _TABLE.drop(engine)
    existing = set(sa.inspect(engine).get_table_names())

    def interrupt(*args: object, **kwargs: object) -> None:
        raise RuntimeError("migration interrupted")

    try:
        with monkeypatch.context() as patch:
            if failure_point == "stamp":
                patch.setattr(HeadMaintainer, "update_to_step", interrupt)
            else:
                patch.setattr(Operations, "create_index", interrupt)
            with pytest.raises(RuntimeError, match="migration interrupted"):
                _migrate_on_one_connection(engine, _REVISION)
        assert _get_current_db_revision(engine) == _PREVIOUS
        _migrate_on_one_connection(engine, _REVISION)
        inspector = sa.inspect(engine)
        assert set(inspector.get_table_names()) == existing | {_TABLE.name}
        assert inspector.get_pk_constraint(_TABLE.name)["constrained_columns"] == [
            "workspace_id",
            "project_id",
            "ticket_id",
            "session_id",
        ]
        assert not inspector.get_foreign_keys(_TABLE.name)
        assert {
            index["name"]: index["column_names"] for index in inspector.get_indexes(_TABLE.name)
        } == {
            "ix_project_ticket_handoffs_pending": [
                "workspace_id",
                "project_id",
                "ticket_id",
                "pending_count",
                "session_id",
            ]
        }
        assert all(
            not column["nullable"] and column["default"] is None
            for column in inspector.get_columns(_TABLE.name)
        )
        recipients = [
            {
                "workspace_id": workspace,
                "project_id": "a" * 32,
                "ticket_id": "b" * 32,
                "session_id": session,
                "generation": 2,
                "pending_count": pending_count,
            }
            for workspace, session, pending_count in (
                (3, "c" * 32, 2),
                (3, "d" * 32, 0),
                (4, "c" * 32, 1),
                (3, "e" * 32, 1),
            )
        ]
        recipient_rows = sa.select(_TABLE).order_by(_TABLE.c.workspace_id, _TABLE.c.session_id)
        expected_rows = sorted(
            recipients, key=lambda recipient: (recipient["workspace_id"], recipient["session_id"])
        )
        with engine.begin() as connection:
            connection.execute(_TABLE.insert(), recipients)
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(_TABLE.insert(), recipients[0])

        query = (
            sa.select(_TABLE.c.session_id, _TABLE.c.pending_count)
            .where(
                _TABLE.c.workspace_id == 3,
                _TABLE.c.project_id == "a" * 32,
                _TABLE.c.ticket_id == "b" * 32,
                _TABLE.c.pending_count > 0,
            )
            .order_by(_TABLE.c.pending_count, _TABLE.c.session_id)
            .limit(1)
        )
        with engine.connect() as connection:
            assert connection.execute(query).one() == ("e" * 32, 1)
            assert connection.execute(query.where(_TABLE.c.pending_count > 1)).one() == (
                "c" * 32,
                2,
            )

        # Model committed DDL with an unsaved version stamp, including existing recipient state.
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _PREVIOUS},
            )
        _migrate_on_one_connection(engine, _REVISION)
        with engine.connect() as connection:
            assert connection.execute(recipient_rows).mappings().all() == expected_rows
        _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
        with engine.connect() as connection:
            assert connection.execute(recipient_rows).mappings().all() == expected_rows
        assert _get_current_db_revision(engine) == _PREVIOUS
        _migrate_on_one_connection(engine, _REVISION)
        with engine.connect() as connection:
            assert connection.execute(query).one() == ("e" * 32, 1)
            assert connection.execute(recipient_rows).mappings().all() == expected_rows
    finally:
        _migrate_on_one_connection(engine, "head")


@pytest.mark.parametrize("schema_path", ["migration", "metadata"])
@pytest.mark.parametrize("dialect_name", ["sqlite", "cloudflare_d1+local_sqlite"])
def test_handoff_keys_have_identical_sqlite_bounds(schema_path: str, dialect_name: str) -> None:
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    # Reuse the migration suite's D1 dialect and Alembic registration.
    import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
    engine = sa.create_engine(f"{dialect_name}://")
    try:
        with engine.begin() as connection:
            if schema_path == "metadata":
                _TABLE.create(connection)
            else:
                migration = import_module(
                    "omnigent.db.migrations.versions.a61f4c9d2e83_add_project_ticket_handoffs"
                )
                with Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()
            connection.execute(
                _TABLE.insert(),
                {
                    "workspace_id": 3,
                    "project_id": "a" * 32,
                    "ticket_id": "b" * 32,
                    "session_id": "c" * 32,
                    "generation": 1,
                    "pending_count": 2,
                },
            )
        for column, invalid_values in {
            **dict.fromkeys(
                ("project_id", "ticket_id", "session_id"), (b"", b"x" * 15, b"x" * 17)
            ),
            "workspace_id": ("bad", 1.5),
            "generation": ("bad", 1.5),
            "pending_count": ("bad", 1.5),
        }.items():
            for value in invalid_values:
                with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
                    connection.execute(
                        sa.text(f"UPDATE project_ticket_handoffs SET {column} = :value"),
                        {"value": value},
                    )
        assert all(column.server_default is None for column in _TABLE.columns)
        assert [column.type.compile(dialect=mysql.dialect()) for column in _TABLE.columns] == [
            "BIGINT",
            "BINARY(16)",
            "BINARY(16)",
            "BINARY(16)",
            "INTEGER",
            "INTEGER",
        ]
    finally:
        engine.dispose()
