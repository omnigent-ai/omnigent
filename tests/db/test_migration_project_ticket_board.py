"""The project ticket board tables migration (d708d1f74e10) and the models it must match.

Checks both schema paths (the migration and the ORM metadata) for each table's
columns, nullability, primary key, indexes and SQLite-family bounds, that there
are no foreign keys (schema Rule R032) or SQL defaults, the MySQL column types,
that no existing table changes, and that the downgrade drops the tables.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy import orm
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.schema import CreateTable

from omnigent.db.db_models import (
    SqlProjectIdentity,
    SqlProjectShare,
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlProjectTicketSession,
)
from omnigent.db.utils import _build_alembic_config, clear_engine_cache, get_or_create_engine

_PREVIOUS = "47d3e8fc3e25"
_REVISION = "d708d1f74e10"
_MODELS = (
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlProjectTicketSession,
    SqlProjectIdentity,
    SqlProjectShare,
)
_SCHEMA_PATHS = [
    "migration",
    "metadata",
    pytest.param(
        "configured",
        marks=pytest.mark.skipif(
            not os.environ.get("OMNIGENT_TEST_DB_URI"), reason="needs a configured database"
        ),
    ),
]

# Each table's columns in order, as (name, MySQL type, nullable).
_COLUMNS: dict[str, list[tuple[str, str, bool]]] = {
    "project_tickets": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("id", "BINARY(16)", False),
        ("title", "VARBINARY(1024)", False),
        ("description", "VARBINARY(16383)", False),
        ("stage_id", "VARCHAR(64)", False),
        ("tags", "VARBINARY(4096)", False),
        ("related_ids", "VARBINARY(1024)", True),
        ("latest_update", "VARBINARY(2048)", False),
        ("requested_by", "VARCHAR(256)", True),
        ("comment_count", "INTEGER", False),
        ("next_event_position", "INTEGER", False),
        ("created_at", "BIGINT", False),
        ("updated_at", "BIGINT", False),
        ("owner_id", "VARCHAR(256) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin", True),
        ("assignee_id", "BINARY(16)", True),
        ("kind", "VARCHAR(64)", True),
        ("status", "SMALLINT", False),
        ("completion_summary", "VARBINARY(8192)", True),
        ("plan", "VARBINARY(16383)", True),
        ("review_summary", "VARBINARY(8192)", True),
        ("number", "BIGINT", True),
    ],
    "project_ticket_events": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("ticket_id", "BINARY(16)", False),
        ("id", "BINARY(16)", False),
        ("position", "INTEGER", False),
        ("kind", "SMALLINT", False),
        ("user_id", "VARCHAR(128)", True),
        ("session_id", "BINARY(16)", True),
        ("agent_id", "BINARY(16)", True),
        ("payload", "VARBINARY(16383)", False),
        ("created_at", "BIGINT", False),
        ("notification_state", "SMALLINT", False),
    ],
    "project_ticket_sessions": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("ticket_id", "BINARY(16)", False),
        ("session_id", "BINARY(16)", False),
        ("involvement", "VARBINARY(2048)", True),
        ("created_at", "BIGINT", False),
    ],
    "project_identities": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("id", "BINARY(16)", False),
        ("name", "VARBINARY(1024)", False),
        ("instructions", "VARBINARY(16383)", False),
        ("session_overrides", "VARBINARY(16383)", True),
        ("active_session_id", "BINARY(16)", True),
        ("created_by_session_id", "BINARY(16)", True),
        ("created_at", "BIGINT", False),
        ("updated_at", "BIGINT", True),
        ("agent_id", "BINARY(16)", True),
        ("model", "VARCHAR(256)", True),
        ("effort", "VARCHAR(64)", True),
        ("scope", "VARBINARY(16383)", True),
        ("project_agent_id", "BINARY(16)", True),
    ],
    "project_shares": [
        ("workspace_id", "BIGINT", False),
        ("project_id", "BINARY(16)", False),
        ("user_id", "VARCHAR(128)", False),
        ("level", "SMALLINT", False),
        ("created_at", "BIGINT", False),
        ("created_by", "VARCHAR(128)", True),
        ("role", "VARCHAR(16)", False),
    ],
}
_PRIMARY_KEYS = {
    "project_tickets": ["workspace_id", "project_id", "id"],
    "project_ticket_events": ["workspace_id", "project_id", "ticket_id", "id"],
    "project_ticket_sessions": ["workspace_id", "project_id", "ticket_id", "session_id"],
    "project_identities": ["workspace_id", "project_id", "id"],
    "project_shares": ["workspace_id", "project_id", "user_id"],
}
# Every secondary index; all are non-unique.
_INDEXES = {
    "project_tickets": {
        "ix_project_tickets_created": ["workspace_id", "project_id", "created_at", "id"],
        "ix_project_tickets_stage": ["workspace_id", "project_id", "stage_id", "created_at", "id"],
        "ix_project_tickets_owner": [
            "workspace_id",
            "project_id",
            "owner_id",
            "stage_id",
            "created_at",
            "id",
        ],
        "ix_project_tickets_assignee": [
            "workspace_id",
            "project_id",
            "assignee_id",
            "stage_id",
            "created_at",
            "id",
        ],
        "ix_project_tickets_kind": [
            "workspace_id",
            "project_id",
            "kind",
            "stage_id",
            "created_at",
            "id",
        ],
        "ix_project_tickets_status": [
            "workspace_id",
            "project_id",
            "status",
            "created_at",
            "id",
        ],
        "ux_project_tickets_number": ["workspace_id", "number"],
    },
    "project_ticket_events": {
        "ix_project_ticket_events_position": [
            "workspace_id",
            "project_id",
            "ticket_id",
            "position",
            "id",
        ],
        "ix_project_ticket_events_kind": [
            "workspace_id",
            "project_id",
            "ticket_id",
            "kind",
            "position",
            "id",
        ],
        "ix_project_ticket_events_notification": [
            "notification_state",
            "workspace_id",
            "project_id",
            "ticket_id",
            "position",
            "id",
        ],
    },
    "project_ticket_sessions": {
        "ix_project_ticket_sessions_created": [
            "workspace_id",
            "project_id",
            "ticket_id",
            "created_at",
            "session_id",
        ],
    },
    "project_identities": {
        "ix_project_identities_created": ["workspace_id", "project_id", "created_at", "id"],
    },
    "project_shares": {
        "ix_project_shares_user": ["workspace_id", "user_id", "project_id"],
    },
}


# Columns the feature board added with ALTER ... ADD COLUMN carry their server defaults and the
# one unique index; every other column in these tables has no SQL default.
_SERVER_DEFAULTS: dict[str, set[str]] = {"project_tickets": {"status"}, "project_shares": {"role"}}
_UNIQUE_INDEXES: dict[str, set[str]] = {"project_tickets": {"ux_project_tickets_number"}}
# SQLite typeof CHECKs on the columns added by ADD COLUMN exist only on metadata-created tables.
# The feature board's summary text is size-checked by its envelope type, not a SQLite CHECK.
_UNBOUNDED_IN_SQLITE: dict[str, set[str]] = {
    "project_tickets": {"status", "number", "completion_summary", "plan", "review_summary"},
    "project_identities": {"model", "effort", "scope", "project_agent_id"},
    "project_shares": {"role"},
}
_CHECKS_ABSENT_AFTER_UPGRADE: dict[str, set[str]] = {
    "project_tickets": {"ck_project_tickets_status_integer", "ck_project_tickets_number_integer"}
}


@pytest.fixture
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or just the five tables from ORM metadata."""
    if request.param == "configured":
        yield get_or_create_engine(request.getfixturevalue("db_uri"))
        return
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    if request.param == "metadata":
        engine = sa.create_engine(uri)
        for model in _MODELS:
            model.__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.mark.parametrize("table", list(_COLUMNS))
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_columns_keys_and_indexes(db_engine: Engine, table: str) -> None:
    """Columns in order with their nullability and no SQL defaults, the owner-first
    primary key, exactly the named non-unique indexes, and no foreign keys."""
    inspector = sa.inspect(db_engine)
    columns = inspector.get_columns(table)
    assert [(column["name"], column["nullable"]) for column in columns] == [
        (name, nullable) for name, _, nullable in _COLUMNS[table]
    ]
    assert {column["name"] for column in columns if column["default"] is not None} == (
        _SERVER_DEFAULTS.get(table, set())
    )
    assert inspector.get_pk_constraint(table)["constrained_columns"] == _PRIMARY_KEYS[table]
    indexes = {index["name"]: index for index in inspector.get_indexes(table)}
    assert {name: index["column_names"] for name, index in indexes.items()} == _INDEXES[table]
    assert {name for name, index in indexes.items() if index["unique"]} == (
        _UNIQUE_INDEXES.get(table, set())
    )
    assert inspector.get_foreign_keys(table) == []


@pytest.mark.parametrize("model", _MODELS, ids=lambda model: model.__tablename__)
def test_model_column_types(model: Any) -> None:
    """On MySQL, IDs are BINARY(16) and envelopes VARBINARY of their cap, never a BLOB."""
    dialect = mysql.dialect()
    table = model.__table__
    assert [
        (column.name, column.type.compile(dialect=dialect), column.nullable)
        for column in table.columns
    ] == _COLUMNS[table.name]
    if model is SqlProjectTicket:
        for other_dialect in (postgresql.dialect(), sqlite.dialect()):
            ddl = str(CreateTable(table).compile(dialect=other_dialect))
            assert "owner_id VARCHAR(256)," in ddl


def _check_constraints(engine: Engine) -> dict[str, set[tuple[str, str]]]:
    inspector = sa.inspect(engine)
    return {
        table: {
            (check["name"], " ".join(check["sqltext"].split()))
            for check in inspector.get_check_constraints(table)
        }
        for table in _COLUMNS
    }


def test_sqlite_bounds_match_between_migration_and_metadata(tmp_path: Path) -> None:
    """The migration and the models create the same SQLite-family CHECKs."""
    migrated = get_or_create_engine(f"sqlite:///{tmp_path / 'migrated.db'}")
    created = sa.create_engine(f"sqlite:///{tmp_path / 'created.db'}")
    for model in _MODELS:
        model.__table__.create(created)
    try:
        migrated_checks = _check_constraints(migrated)
        expected = {
            table: {
                check
                for check in checks
                if check[0] not in _CHECKS_ABSENT_AFTER_UPGRADE.get(table, set())
            }
            for table, checks in _check_constraints(created).items()
        }
        assert migrated_checks == expected
        # Every column of every table carries at least one bound.
        for table, columns in _COLUMNS.items():
            bounded = {
                name.removeprefix(f"ck_{table}_").rsplit("_", 1)[0]
                for name, _ in migrated_checks[table]
            }
            assert bounded == {name for name, _, _ in columns} - _UNBOUNDED_IN_SQLITE.get(
                table, set()
            )
    finally:
        created.dispose()
        migrated.dispose()
        clear_engine_cache()


def _ticket(tickets: sa.Table, **values: object) -> sa.Insert:
    row = {
        "workspace_id": 1,
        "project_id": b"p" * 16,
        "id": b"t" * 16,
        "title": b"title",
        "description": b"description",
        "stage_id": "open",
        "tags": b"[]",
        "related_ids": None,
        "latest_update": b"",
        "requested_by": None,
        "comment_count": 0,
        "next_event_position": 0,
        "created_at": 1,
        "updated_at": 1,
    }
    return tickets.insert().values(**{**row, **values})


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_ticket_rows_are_unique_and_bounded(db_engine: Engine) -> None:
    """A ticket ID is unique within its project, and values over their declared bounds
    are refused. PostgreSQL and CockroachDB binary types have no length, so there the
    application's write check is the binary bound."""
    tickets = sa.Table("project_tickets", sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(_ticket(tickets))
        conn.execute(_ticket(tickets, project_id=b"q" * 16))
        conn.execute(
            _ticket(
                tickets, id=b"b" * 16, owner_id="😀" * 256, kind="😀" * 64, assignee_id=b"a" * 16
            )
        )
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(_ticket(tickets))
    oversized_values: list[dict[str, object]] = [
        {"stage_id": "s" * 257},
        {"owner_id": "😀" * 257},
        {"kind": "😀" * 65},
        {"comment_count": "not-a-number"},
    ]
    if db_engine.dialect.name not in ("postgresql", "cockroachdb"):
        oversized_values += [
            {"title": b"x" * 1_025},
            {"description": b"x" * 16_384},
            {"related_ids": b"x" * 1_025},
            {"id": b"x" * 17},
            {"assignee_id": b"x" * 17},
        ]
    if db_engine.dialect.name in {"sqlite", "cloudflare_d1"}:
        oversized_values.append({"assignee_id": b"x" * 15})
    for oversized in oversized_values:
        with pytest.raises(DBAPIError), db_engine.begin() as conn:
            conn.execute(_ticket(tickets, **{"id": b"u" * 16, **oversized}))


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_share_rows_are_unique_per_grantee(db_engine: Engine) -> None:
    """One share per user per project; 128 four-byte characters fit and 129 do not."""
    shares = sa.Table("project_shares", sa.MetaData(), autoload_with=db_engine)

    def share(**values: object) -> sa.Insert:
        row = {"workspace_id": 1, "project_id": b"p" * 16, "user_id": "alice", "level": 1}
        return shares.insert().values(**{**row, "created_at": 1, "created_by": None, **values})

    with db_engine.begin() as conn:
        conn.execute(share())
        conn.execute(share(user_id="😀" * 128, level=2))
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(share(level=3))
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(share(user_id="😀" * 128 + "a"))


def _schema(engine: Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    return {
        table: (
            [
                (column["name"], str(column["type"]), column["nullable"])
                for column in inspector.get_columns(table)
            ],
            inspector.get_pk_constraint(table)["constrained_columns"],
            sorted(
                (index["name"], tuple(index["column_names"]))
                for index in inspector.get_indexes(table)
            ),
        )
        for table in inspector.get_table_names()
    }


def test_downgrade_drops_only_the_new_tables_and_upgrade_restores_them(tmp_path: Path) -> None:
    """The upgrade adds the five tables and changes no existing table; the downgrade
    removes exactly those five."""
    uri = f"sqlite:///{tmp_path / 'board.db'}"
    engine = sa.create_engine(uri)
    config = _build_alembic_config(uri)

    def migrate(step: Any, target: str) -> None:
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            step(config, target)

    migrate(command.upgrade, "8e1a06fad781")
    migrate(command.upgrade, _REVISION)
    with_tables = _schema(engine)
    # Only this branch steps back: the sibling branch that also starts at _PREVIOUS
    # (scheduled-task notifications) stays applied.
    migrate(command.downgrade, f"{_REVISION}@-1")
    without_tables = _schema(engine)
    assert without_tables == {
        table: shape for table, shape in with_tables.items() if table not in _COLUMNS
    }
    assert set(with_tables) - set(without_tables) == set(_COLUMNS)

    migrate(command.upgrade, _REVISION)
    assert _schema(engine) == with_tables

    engine.dispose()
    clear_engine_cache()


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_identity_session_overrides_round_trip_compressed_and_bounded(db_engine: Engine) -> None:
    """A role's overrides are compressed JSON text: NULL inherits, a value reads back
    unchanged, and a stored value over the column's cap is refused on write."""
    overrides = '{"model": "example-model", "effort": "high", "workspace": "/srv/repo"}'
    with orm.Session(db_engine) as session, session.begin():
        session.add_all(
            [
                SqlProjectIdentity(
                    workspace_id=1,
                    project_id="a" * 32,
                    id="b" * 32,
                    name="Lead",
                    instructions="",
                    session_overrides=None,
                    created_at=1,
                ),
                SqlProjectIdentity(
                    workspace_id=1,
                    project_id="a" * 32,
                    id="c" * 32,
                    name="Reviewer",
                    instructions="",
                    session_overrides=overrides,
                    created_at=2,
                ),
            ]
        )
    with orm.Session(db_engine) as session:
        stored = dict(
            session.execute(
                sa.select(SqlProjectIdentity.id, SqlProjectIdentity.session_overrides)
            ).all()
        )
    assert stored == {"b" * 32: None, "c" * 32: overrides}
    # Random hex compresses to about half its length, well over the 16,383-byte cap.
    incompressible = os.urandom(20_000).hex()
    with pytest.raises(sa.exc.StatementError, match="exceeds size limit"):
        with orm.Session(db_engine) as session, session.begin():
            session.add(
                SqlProjectIdentity(
                    workspace_id=1,
                    project_id="a" * 32,
                    id="d" * 32,
                    name="Big",
                    instructions="",
                    session_overrides=incompressible,
                    created_at=3,
                )
            )
