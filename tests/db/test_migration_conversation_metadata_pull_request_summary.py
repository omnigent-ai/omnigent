"""Tests for the conversation metadata ``pull_request_summary`` migration (6b0151858a64).

The migration and the ORM model both add a nullable, bounded binary column with
no database default; existing rows read ``NULL``, and downgrading drops the column.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects import mysql

from omnigent.db.compression import CompressedText
from omnigent.db.db_models import PULL_REQUEST_SUMMARY_MAX_STORED_BYTES, SqlConversationMetadata
from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_PREVIOUS = "c41f7a92d5b6"
_REVISION = "6b0151858a64"
_TABLE = "omnigent_conversation_metadata"
_COLUMN = "pull_request_summary"
_SESSION_ID = bytes.fromhex("0123456789abcdef0123456789abcdef")


def _migrate(uri: str, engine: sa.Engine, step: str, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        getattr(command, step)(config, revision)


def _columns(engine: sa.Engine) -> dict[str, dict[str, object]]:
    return {column["name"]: dict(column) for column in sa.inspect(engine).get_columns(_TABLE)}


@pytest.fixture
def database(tmp_path: Path) -> Iterator[tuple[str, sa.Engine]]:
    uri = f"sqlite:///{tmp_path / 'metadata.db'}"
    engine = sa.create_engine(uri)
    try:
        yield uri, engine
    finally:
        engine.dispose()
        clear_engine_cache()


def test_model_and_migration_declare_the_same_bounded_column() -> None:
    migration = importlib.import_module(
        "omnigent.db.migrations.versions."
        "6b0151858a64_add_pull_request_summary_to_conversation_metadata"
    )
    column = SqlConversationMetadata.__table__.c.pull_request_summary
    assert column.nullable
    assert isinstance(column.type, CompressedText)
    assert column.type.max_stored_bytes == PULL_REQUEST_SUMMARY_MAX_STORED_BYTES
    assert column.server_default is None
    assert SqlConversationMetadata.pull_request_summary.property.deferred
    mysql_dialect = mysql.dialect()
    expected = f"VARBINARY({PULL_REQUEST_SUMMARY_MAX_STORED_BYTES})"
    assert column.type.load_dialect_impl(mysql_dialect).compile(dialect=mysql_dialect) == expected
    assert migration._COLUMN_TYPE.compile(dialect=mysql_dialect) == expected
    # SQLite and D1 enforce no length, so the model and migration bound it with one CHECK.
    checks = {
        constraint.name
        for constraint in SqlConversationMetadata.__table__.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    assert migration._SIZE_CHECK in checks
    assert migration._MAX_STORED_BYTES == PULL_REQUEST_SUMMARY_MAX_STORED_BYTES


def _set_summary(engine: sa.Engine, value: bytes) -> None:
    with engine.begin() as conn:
        conn.execute(
            sa.text(f"UPDATE {_TABLE} SET {_COLUMN} = :value WHERE id = :id"),
            {"value": value, "id": _SESSION_ID},
        )


def _stamp(engine: sa.Engine, revision: str) -> None:
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE alembic_version SET version_num = :rev"), {"rev": revision})


def test_upgrade_adds_a_bounded_column_and_keeps_rows(database: tuple[str, sa.Engine]) -> None:
    uri, engine = database
    _migrate(uri, engine, "upgrade", _PREVIOUS)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (workspace_id, id, kind, git_branch) "
                "VALUES (0, :id, 1, 'main')"
            ),
            {"id": _SESSION_ID},
        )

    _migrate(uri, engine, "upgrade", _REVISION)

    column = _columns(engine)[_COLUMN]
    assert column["nullable"] is True
    assert column["default"] is None
    assert isinstance(column["type"], sa.LargeBinary)
    with engine.connect() as conn:
        row = conn.execute(sa.text(f"SELECT git_branch, {_COLUMN} FROM {_TABLE}")).one()
    assert tuple(row) == ("main", None)
    # Raw writes, which skip the application cap, are bounded by the CHECK.
    widest = b"x" * PULL_REQUEST_SUMMARY_MAX_STORED_BYTES
    _set_summary(engine, widest)
    with pytest.raises(sa.exc.IntegrityError):
        _set_summary(engine, widest + b"x")
    with engine.connect() as conn:
        stored = conn.execute(sa.text(f"SELECT {_COLUMN} FROM {_TABLE}")).scalar_one()
    assert bytes(stored) == widest


def test_retries_after_a_lost_version_stamp_and_downgrade_keeps_the_document(
    database: tuple[str, sa.Engine],
) -> None:
    uri, engine = database
    _migrate(uri, engine, "upgrade", _REVISION)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                f"INSERT INTO {_TABLE} (workspace_id, id, kind, pull_requests, {_COLUMN}) "
                "VALUES (0, :id, 1, :document, :summary)"
            ),
            {"id": _SESSION_ID, "document": b"document", "summary": b"summary"},
        )
    # The schema change committed, and its version stamp did not.
    _stamp(engine, _PREVIOUS)

    _migrate(uri, engine, "upgrade", _REVISION)

    with engine.connect() as conn:
        assert conn.execute(sa.text(f"SELECT {_COLUMN} FROM {_TABLE}")).scalar_one() == b"summary"

    _migrate(uri, engine, "downgrade", _PREVIOUS)
    _stamp(engine, _REVISION)
    _migrate(uri, engine, "downgrade", _PREVIOUS)

    assert _COLUMN not in _columns(engine)
    with engine.connect() as conn:
        assert conn.execute(sa.text(f"SELECT pull_requests FROM {_TABLE}")).scalar_one() == (
            b"document"
        )
    # The dropped column's CHECK goes with it, so the table still takes writes.
    with engine.begin() as conn:
        conn.execute(
            sa.text(f"UPDATE {_TABLE} SET pull_requests = :document"), {"document": b"x" * 4_096}
        )
