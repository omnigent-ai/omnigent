"""The ask-record schema, idempotency key, and isolated migration rollback."""

from __future__ import annotations

from importlib import import_module
from io import StringIO
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateIndex, CreateTable, DropIndex, DropTable

from omnigent.db.db_models import SqlProjectTicketAskRecord
from omnigent.db.utils import _build_alembic_config
from tests._helpers.migrations import migration_connection, scratch_migration_engine

_MIGRATION = "omnigent.db.migrations.versions.a6c29f4d8e31_add_project_ticket_ask_records"
_PREVIOUS = "c41f7a92d5b6"
_TABLE = SqlProjectTicketAskRecord.__table__


@pytest.mark.parametrize(
    "dialect",
    [mysql.dialect(), postgresql.dialect(), sqlite.dialect()],
    ids=["mysql", "postgresql", "sqlite"],
)
def test_migration_ddl_matches_the_model(dialect: sa.Dialect) -> None:
    """The actual migration and metadata emit the same types, bounds, and indexes."""
    migration = import_module(_MIGRATION)
    output = StringIO()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.upgrade()
    model_ddl = [str(CreateTable(_TABLE).compile(dialect=dialect))]
    model_ddl.extend(str(CreateIndex(index).compile(dialect=dialect)) for index in _TABLE.indexes)
    expected = "; ".join(statement.strip() for statement in model_ddl) + ";"
    assert " ".join(output.getvalue().split()) == " ".join(expected.split())
    if dialect.name == "mysql":
        assert "responder_id VARCHAR(256) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin" in (
            output.getvalue()
        )
    output.seek(0)
    output.truncate()
    with Operations.context(context):
        migration.downgrade()
    model_ddl = [str(DropIndex(index).compile(dialect=dialect)) for index in _TABLE.indexes]
    model_ddl.append(str(DropTable(_TABLE).compile(dialect=dialect)))
    expected = "; ".join(statement.strip() for statement in model_ddl) + ";"
    assert " ".join(output.getvalue().split()) == " ".join(expected.split())


def test_upgrade_enforces_ask_identity_and_downgrade_removes_only_its_table(
    tmp_path: Path,
) -> None:
    """Retries deduplicate; new asks and other viewers, projects, and tenants stay distinct."""
    migration = import_module(_MIGRATION)
    assert migration.down_revision == _PREVIOUS
    with scratch_migration_engine(tmp_path / "asks.db", _PREVIOUS, root_uri=None) as engine:
        previous_tables = set(sa.inspect(engine).get_table_names())
        config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
        with migration_connection(engine) as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, migration.revision)

        inspector = sa.inspect(engine)
        assert set(inspector.get_table_names()) == previous_tables | {_TABLE.name}
        columns = inspector.get_columns(_TABLE.name)
        assert [(column["name"], column["nullable"]) for column in columns] == [
            (column.name, column.nullable) for column in _TABLE.columns
        ]
        assert all(column["default"] is None for column in columns)
        assert inspector.get_pk_constraint(_TABLE.name)["constrained_columns"] == [
            "workspace_id",
            "id",
        ]
        assert inspector.get_foreign_keys(_TABLE.name) == []
        assert inspector.get_unique_constraints(_TABLE.name) == [
            {
                "name": "uq_project_ticket_ask_records_ask_responder",
                "column_names": [
                    "workspace_id",
                    "project_id",
                    "ticket_id",
                    "ask_event_id",
                    "responder_id",
                ],
            }
        ]
        indexes = inspector.get_indexes(_TABLE.name)
        assert {
            index["name"]: (index["column_names"], bool(index["unique"])) for index in indexes
        } == {
            "ix_project_ticket_ask_records_responder_state_updated": (
                ["workspace_id", "responder_id", "state", "updated_at", "id"],
                False,
            )
        }

        row = {
            "workspace_id": 0,
            "id": "1" * 32,
            "project_id": "2" * 32,
            "ticket_id": "3" * 32,
            "responder_id": "viewer@example.com",
            "ask_event_id": "4" * 32,
            "state": 1,
            "created_at": 10,
            "updated_at": 10,
            "done_at": None,
        }
        with engine.begin() as connection:
            connection.execute(_TABLE.insert(), row)
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": _PREVIOUS},
            )
        with migration_connection(engine) as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, migration.revision)
        inspector = sa.inspect(engine)
        assert [
            (column["name"], str(column["type"]), column["nullable"], column["default"])
            for column in inspector.get_columns(_TABLE.name)
        ] == [
            (column["name"], str(column["type"]), column["nullable"], column["default"])
            for column in columns
        ]
        assert inspector.get_indexes(_TABLE.name) == indexes
        with engine.connect() as connection:
            assert connection.execute(sa.select(_TABLE)).mappings().one() == row
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(_TABLE.insert(), {**row, "id": "5" * 32})
        with engine.begin() as connection:
            for number, overrides in enumerate(
                [
                    {"ask_event_id": "6" * 32},
                    {"responder_id": "Viewer@example.com"},
                    {"project_id": "7" * 32},
                    {"workspace_id": 1},
                ],
                start=8,
            ):
                connection.execute(_TABLE.insert(), {**row, "id": f"{number:032x}", **overrides})
            connection.execute(
                _TABLE.update()
                .where(_TABLE.c.workspace_id == 0, _TABLE.c.id == row["id"])
                .values(state=2, updated_at=20, done_at=20)
            )
            assert (
                connection.execute(
                    sa.select(_TABLE.c.done_at).where(
                        _TABLE.c.workspace_id == 0, _TABLE.c.id == row["id"]
                    )
                ).scalar_one()
                == 20
            )
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                _TABLE.insert(), {**row, "id": "f" * 32, "ask_event_id": "f" * 32, "state": 3}
            )

        # Four-byte characters exercise the full utf8mb4 byte boundary.
        with engine.begin() as connection:
            connection.execute(
                _TABLE.insert(), {**row, "id": "c" * 32, "responder_id": "\U0001f642" * 256}
            )
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(
                _TABLE.insert(), {**row, "id": "d" * 32, "responder_id": "\U0001f642" * 257}
            )

        with migration_connection(engine) as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, _PREVIOUS)
        assert set(sa.inspect(engine).get_table_names()) == previous_tables
