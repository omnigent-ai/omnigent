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

_PREVIOUS = "6f11a0d98172"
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


def test_model_declares_a_deferred_bounded_compressed_column() -> None:
    column = SqlConversationMetadata.__table__.c.pull_request_summary
    assert column.nullable
    assert isinstance(column.type, CompressedText)
    assert column.type.max_stored_bytes == PULL_REQUEST_SUMMARY_MAX_STORED_BYTES
    assert column.server_default is None
    assert SqlConversationMetadata.pull_request_summary.property.deferred
    mysql_type = column.type.load_dialect_impl(mysql.dialect())
    assert mysql_type.compile(dialect=mysql.dialect()) == (
        f"VARBINARY({PULL_REQUEST_SUMMARY_MAX_STORED_BYTES})"
    )


def test_migration_declares_the_same_bounded_mysql_type() -> None:
    migration = importlib.import_module(
        "omnigent.db.migrations.versions."
        "6b0151858a64_add_pull_request_summary_to_conversation_metadata"
    )
    mysql_dialect = mysql.dialect()
    assert migration._COLUMN_TYPE.compile(dialect=mysql_dialect) == (
        f"VARBINARY({PULL_REQUEST_SUMMARY_MAX_STORED_BYTES})"
    )


def test_upgrade_adds_the_column_and_keeps_rows(database: tuple[str, sa.Engine]) -> None:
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


def test_upgrade_skips_an_existing_column(database: tuple[str, sa.Engine]) -> None:
    uri, engine = database
    _migrate(uri, engine, "upgrade", _PREVIOUS)
    with engine.begin() as conn:
        conn.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} BLOB"))

    _migrate(uri, engine, "upgrade", _REVISION)

    assert _COLUMN in _columns(engine)


def test_downgrade_drops_the_column(database: tuple[str, sa.Engine]) -> None:
    uri, engine = database
    _migrate(uri, engine, "upgrade", _REVISION)

    _migrate(uri, engine, "downgrade", _PREVIOUS)

    assert _COLUMN not in _columns(engine)
