"""The ``session_read_states`` table migration (5c1956797b51) and the model it must match.

Checks both schema paths (the migration and the ORM metadata) for the table's
columns, primary key, session index and SQLite-family checks, that it has no
database-level foreign key (schema Rule R032), and that its upgrade and downgrade
can be retried after their DDL committed but the version stamp did not.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError

from omnigent.db.db_models import SqlSessionReadState
from omnigent.db.utils import _get_current_db_revision, clear_engine_cache, get_or_create_engine
from tests.db.test_migration_beta_events_purge_index import engine as engine
from tests.db.test_migration_scheduled_tasks import _migrate_on_one_connection

_PREVIOUS = "2f989bb985f7"
_REVISION = "5c1956797b51"
_TABLE = "session_read_states"
_INDEX = "ix_session_read_states_session_id"
_SQLITE_SCHEMA_PATHS = ["migration", "metadata"]
_SCHEMA_PATHS = [
    *_SQLITE_SCHEMA_PATHS,
    pytest.param(
        "configured",
        marks=pytest.mark.skipif(
            not os.environ.get("OMNIGENT_TEST_DB_URI"), reason="needs a configured database"
        ),
    ),
]


@pytest.fixture
def db_engine(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Engine]:
    """A migrated database, or just the read-state table from ORM metadata."""
    if request.param == "configured":
        yield get_or_create_engine(request.getfixturevalue("db_uri"))
        return
    uri = f"sqlite:///{tmp_path / 'test.db'}"
    if request.param == "metadata":
        engine = sa.create_engine(uri)
        SqlSessionReadState.__table__.create(engine)
    else:
        engine = get_or_create_engine(uri)
    try:
        yield engine
    finally:
        engine.dispose()
        clear_engine_cache()


def _read_state(read_states: sa.Table, **values: object) -> sa.Insert:
    row = {
        "workspace_id": 1,
        "user_id": "alice@example.com",
        "session_id": b"s" * 16,
        "last_seen": 1_700_000_000,
        "unread": False,
        "revision": 1,
    }
    return read_states.insert().values(**{**row, **values})


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_columns_primary_key_and_index(db_engine: Engine) -> None:
    """Six NOT NULL columns without DB defaults, one row per user per session, and a
    non-unique session index for deleting every user's row with the session."""
    inspector = sa.inspect(db_engine)
    columns = {column["name"]: column for column in inspector.get_columns(_TABLE)}
    assert set(columns) == {
        "workspace_id",
        "user_id",
        "session_id",
        "last_seen",
        "unread",
        "revision",
    }
    assert all(column["nullable"] is False for column in columns.values())
    assert all(column["default"] is None for column in columns.values())
    assert columns["user_id"]["type"].length == 128
    assert inspector.get_pk_constraint(_TABLE)["constrained_columns"] == [
        "workspace_id",
        "user_id",
        "session_id",
    ]
    indexes = {index["name"]: index for index in inspector.get_indexes(_TABLE)}
    assert indexes[_INDEX]["column_names"] == [
        "workspace_id",
        "session_id",
        "user_id",
    ]
    assert not indexes[_INDEX]["unique"]
    assert inspector.get_foreign_keys(_TABLE) == []


@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_rows_are_unique_per_user_and_session_and_bounded(db_engine: Engine) -> None:
    """A second row for the same user and session is refused, user ids differing only
    by case are separate readers, and SQLite caps user ids at 512 stored bytes."""
    read_states = sa.Table(_TABLE, sa.MetaData(), autoload_with=db_engine)
    with db_engine.begin() as conn:
        conn.execute(_read_state(read_states))
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(_read_state(read_states, unread=True, revision=2))
    with db_engine.begin() as conn:
        conn.execute(_read_state(read_states, user_id="Alice@example.com"))
        conn.execute(_read_state(read_states, session_id=b"t" * 16))
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(_read_state(read_states, user_id="a" * 513))
    # 129 characters and 513 bytes: over the width everywhere, and over the byte cap on SQLite.
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(_read_state(read_states, user_id="😀" * 128 + "a"))
    with db_engine.begin() as conn:
        conn.execute(_read_state(read_states, user_id="😀" * 128))
        stored = conn.execute(sa.select(read_states.c.user_id)).scalars()
        assert sorted(stored) == sorted(
            ["alice@example.com", "Alice@example.com", "alice@example.com", "😀" * 128]
        )


@pytest.mark.parametrize("column", ["workspace_id", "last_seen", "revision"])
@pytest.mark.parametrize("db_engine", _SCHEMA_PATHS, indirect=True)
def test_non_integer_values_are_refused(db_engine: Engine, column: str) -> None:
    """A non-integer value in an integer column is refused, even where SQLite would store it."""
    read_states = sa.Table(_TABLE, sa.MetaData(), autoload_with=db_engine)
    with pytest.raises(DBAPIError), db_engine.begin() as conn:
        conn.execute(_read_state(read_states, **{column: "not-a-number"}))


@pytest.mark.parametrize("db_engine", _SQLITE_SCHEMA_PATHS, indirect=True)
def test_sqlite_refuses_a_non_boolean_unread_flag(db_engine: Engine) -> None:
    """SQLite stores any integer in a BOOLEAN column, so a CHECK keeps the flag to 0 or 1."""
    insert = sa.text(
        "INSERT INTO session_read_states "
        "(workspace_id, user_id, session_id, last_seen, unread, revision) "
        "VALUES (1, 'alice@example.com', :session_id, 1700000000, :unread, 1)"
    )
    with db_engine.begin() as conn:
        conn.execute(insert, {"session_id": b"s" * 16, "unread": 1})
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(insert, {"session_id": b"t" * 16, "unread": 2})
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(insert, {"session_id": b"short", "unread": 0})


def test_upgrade_and_downgrade_retry_after_unstamped_ddl(engine: Engine) -> None:
    """Each step skips DDL that committed before its version stamp and restores a missing index."""

    def stamp(revision: str) -> None:
        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": revision},
            )

    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert not sa.inspect(engine).has_table(_TABLE)
    stamp(_REVISION)
    _migrate_on_one_connection(engine, _PREVIOUS, downgrade=True)
    assert _get_current_db_revision(engine) == _PREVIOUS

    _migrate_on_one_connection(engine, _REVISION)
    read_states = sa.Table(_TABLE, sa.MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        conn.execute(_read_state(read_states))
    with engine.begin() as conn:
        {index.name: index for index in read_states.indexes}[_INDEX].drop(conn)
    # The first rerun restores the missing index; the second finds the schema complete.
    for _ in range(2):
        stamp(_PREVIOUS)
        _migrate_on_one_connection(engine, _REVISION)
        assert _get_current_db_revision(engine) == _REVISION
        assert sa.inspect(engine).has_index(_TABLE, _INDEX)
    with engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(read_states)).scalar() == 1
