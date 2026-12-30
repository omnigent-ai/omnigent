"""Ticket ask timestamps preserve legacy rows and survive partial migrations and rollback."""

from __future__ import annotations

import os
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session, undefer

from omnigent.db.db_models import SqlProjectTicket, workspace_scope
from omnigent.db.utils import _build_alembic_config
from tests._helpers.migrations import migration_connection, scratch_migration_engine

_PREVIOUS = "9c27d4e8b6a1"
_REVISION = "a6e8c20d5f91"
_TABLE = "project_tickets"
_INDEX = "ix_project_tickets_ask_open"
_INDEX_COLUMNS = ["workspace_id", "project_id", "ask_open_at", "id"]
_INTEGER_CHECK = "ck_project_tickets_ask_open_at_integer"


def _migrate(engine: sa.Engine, step: str, target: str) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with migration_connection(engine) as connection:
        config.attributes["connection"] = connection
        getattr(command, step)(config, target)


@pytest.fixture(params=["configured", "sqlite_autocommit", "d1_autocommit"])
def previous_revision_engine(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[sa.Engine]:
    """Keep migration retries isolated from the shared worker database."""
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI") if request.param == "configured" else None
    cockroachdb = sa.engine.make_url(root_uri or "sqlite://").get_backend_name() == "cockroachdb"
    path = tmp_path / "tickets.db"
    with scratch_migration_engine(
        path, "base" if cockroachdb else _PREVIOUS, root_uri=root_uri
    ) as engine:
        if cockroachdb:
            # Production bootstraps CockroachDB from metadata instead of historical DDL.
            metadata = sa.MetaData()
            tickets = SqlProjectTicket.metadata.tables[_TABLE].to_metadata(metadata)
            tickets.indexes.remove(
                next(index for index in tickets.indexes if index.name == _INDEX)
            )
            tickets._columns.remove(tickets.c.ask_open_at)
            for constraint in list(tickets.constraints):
                if isinstance(constraint, sa.CheckConstraint):
                    tickets.constraints.remove(constraint)
            with migration_connection(engine) as connection:
                metadata.create_all(connection)
            _migrate(engine, "stamp", _PREVIOUS)
        if request.param == "configured":
            yield engine
        else:
            import_module("tests.db.test_migration_conversation_metadata_sidebar_live_state")
            dialect = (
                "cloudflare_d1+local_sqlite" if request.param == "d1_autocommit" else "sqlite"
            )
            local_engine = sa.create_engine(f"{dialect}:///{path}").execution_options(
                isolation_level="AUTOCOMMIT"
            )
            try:
                yield local_engine
            finally:
                local_engine.dispose()


def _assert_schema(engine: sa.Engine) -> None:
    inspector = sa.inspect(engine)
    column = next(
        column for column in inspector.get_columns(_TABLE) if column["name"] == "ask_open_at"
    )
    timestamp_type = sa.Integer if engine.dialect.name == "cockroachdb" else sa.BigInteger
    assert isinstance(column["type"], timestamp_type)
    assert column["nullable"] and column["default"] is None
    index = next(index for index in inspector.get_indexes(_TABLE) if index["name"] == _INDEX)
    assert index["column_names"] == _INDEX_COLUMNS
    assert not index["unique"]
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _REVISION
        )


def _snapshot(engine: sa.Engine) -> dict[str, Any]:
    inspector = sa.inspect(engine)
    with engine.connect() as connection:
        rows = connection.execute(sa.text(f"SELECT * FROM {_TABLE} ORDER BY id")).all()
    return {
        "columns": [
            (column["name"], str(column["type"]), column["nullable"], column["default"])
            for column in inspector.get_columns(_TABLE)
        ],
        "indexes": inspector.get_indexes(_TABLE),
        "checks": inspector.get_check_constraints(_TABLE),
        "primary_key": inspector.get_pk_constraint(_TABLE),
        "rows": rows,
    }


def test_upgrade_preserves_legacy_rows_and_rollback_keeps_values(
    previous_revision_engine: sa.Engine,
) -> None:
    engine = previous_revision_engine
    ticket = SqlProjectTicket(
        workspace_id=0,
        project_id="1" * 32,
        id="2" * 32,
        title="Keep this ticket",
        description="Keep its details",
        stage_id="open",
        labels=[],
        latest_update="",
        comment_count=0,
        next_event_position=0,
        created_at=1,
        updated_at=1,
    )
    with workspace_scope(0), Session(engine) as session, session.begin():
        session.add(ticket)
    with workspace_scope(0), Session(engine) as session:
        row = session.get(SqlProjectTicket, (0, "1" * 32, "2" * 32))
        assert row is not None and row.title == "Keep this ticket"
        with pytest.raises(sa.exc.InvalidRequestError, match="ask_open_at"):
            _ = row.ask_open_at
    before = _snapshot(engine)
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    after = _snapshot(engine)
    timestamp_type = "INTEGER" if engine.dialect.name == "cockroachdb" else "BIGINT"
    assert after["columns"] == before["columns"] + [("ask_open_at", timestamp_type, True, None)]
    assert [tuple(row) for row in after["rows"]] == [(*row, None) for row in before["rows"]]
    with engine.begin() as connection:
        connection.execute(
            sa.text(f"UPDATE {_TABLE} SET ask_open_at = :raised"), {"raised": 2**40}
        )
    with workspace_scope(0), Session(engine) as session:
        row = session.scalars(
            sa.select(SqlProjectTicket).options(undefer(SqlProjectTicket.ask_open_at))
        ).one()
        assert row.ask_open_at == 2**40
    populated = _snapshot(engine)
    _migrate(engine, "downgrade", _PREVIOUS)
    assert _snapshot(engine) == populated
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    assert _snapshot(engine) == populated
    # A lost version stamp must preserve populated data when the DDL already exists.
    _migrate(engine, "stamp", _PREVIOUS)
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)
    assert _snapshot(engine) == populated


@pytest.mark.parametrize("interruption", ["index", "stamp"])
def test_upgrade_retries_after_committed_steps(
    previous_revision_engine: sa.Engine, interruption: str
) -> None:
    engine = previous_revision_engine

    def interrupt(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
        normalized = statement.upper()
        if (
            interruption == "index"
            and normalized.startswith("CREATE INDEX")
            and _INDEX.upper() in normalized
        ) or (interruption == "stamp" and normalized.startswith("UPDATE ALEMBIC_VERSION")):
            raise RuntimeError("schema step interrupted")

    sa.event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="schema step interrupted"):
            _migrate(engine, "upgrade", _REVISION)
    finally:
        sa.event.remove(engine, "before_cursor_execute", interrupt)
    inspector = sa.inspect(engine)
    assert "ask_open_at" in {column["name"] for column in inspector.get_columns(_TABLE)}
    assert inspector.has_index(_TABLE, _INDEX) is (interruption == "stamp")
    with engine.connect() as connection:
        assert (
            connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            == _PREVIOUS
        )
    _migrate(engine, "upgrade", _REVISION)
    _assert_schema(engine)


@pytest.mark.parametrize("schema", ["migration", "metadata"])
def test_sqlite_integer_bounds_match_the_model(
    previous_revision_engine: sa.Engine, schema: str
) -> None:
    engine = previous_revision_engine
    if engine.dialect.name not in {"sqlite", "cloudflare_d1"}:
        pytest.skip("SQLite-specific integer enforcement")
    if schema == "migration":
        _migrate(engine, "upgrade", _REVISION)
    else:
        SqlProjectTicket.metadata.tables[_TABLE].drop(engine)
        SqlProjectTicket.metadata.tables[_TABLE].create(engine)
    with engine.begin() as connection:
        for value in (None, 2**40):
            connection.execute(
                sa.text(
                    f"INSERT INTO {_TABLE} "
                    "(workspace_id, project_id, id, title, description, stage_id, tags, "
                    "latest_update, comment_count, next_event_position, created_at, updated_at, "
                    "ask_open_at) VALUES "
                    "(0, :project, :ticket, :title, :description, 'open', :tags, :latest, "
                    "0, 0, 1, 1, :raised)"
                ),
                {
                    "project": b"p" * 16,
                    "ticket": (1 if value is None else 2).to_bytes(16, "big"),
                    "title": b"title",
                    "description": b"details",
                    "tags": b"[]",
                    "latest": b"",
                    "raised": value,
                },
            )
    with engine.connect() as connection:
        assert connection.execute(
            sa.text(f"SELECT ask_open_at FROM {_TABLE} ORDER BY id")
        ).all() == [(None,), (2**40,)]
    for value in ("not an integer", b"not an integer", 1.5):
        with (
            pytest.raises(sa.exc.IntegrityError, match=_INTEGER_CHECK),
            engine.begin() as connection,
        ):
            connection.execute(
                sa.text(f"UPDATE {_TABLE} SET ask_open_at = :raised"), {"raised": value}
            )
