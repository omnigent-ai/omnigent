"""SQLite connection setup: every pooled connection carries the engine's PRAGMAs.

:func:`omnigent.db.utils._create_engine` sets ``journal_mode=WAL``,
``busy_timeout=20000``, ``synchronous=NORMAL`` and ``foreign_keys=ON`` once per
DBAPI connection. They are per-connection state, and managed sessions rely on the
connection having them. These tests read them back on fresh and reused pooled
connections, raw and through managed sessions, on an engine that has just run every
schema migration (which toggles ``foreign_keys`` on its connection), and check the
behaviour they buy: foreign keys are enforced and writers wait out a held lock.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from omnigent.db.utils import (
    _create_engine,
    _engine_cache,
    _engine_lock,
    _run_migrations,
    create_small_pool_engine,
    get_or_create_conversation_engine,
    get_or_create_engine,
    make_managed_session_maker,
    shared_read_scope,
)

EXPECTED = {"foreign_keys": 1, "busy_timeout": 20000, "journal_mode": "wal", "synchronous": 1}
HOLD_S = 1.0


def _dbapi_pragmas(dbapi_connection: Any) -> dict[str, object]:
    cursor = dbapi_connection.cursor()
    try:
        return {name: cursor.execute(f"PRAGMA {name}").fetchone()[0] for name in EXPECTED}
    finally:
        cursor.close()


def _session_pragmas(session: Session) -> dict[str, object]:
    return {name: session.execute(text(f"PRAGMA {name}")).scalar() for name in EXPECTED}


@pytest.fixture
def migrated(tmp_path: Path) -> Iterator[tuple[Engine, Path]]:
    """A cached engine on a fresh database that every migration just ran against."""
    db_path = tmp_path / "setup.db"
    uri = f"sqlite:///{db_path}"
    engine = get_or_create_engine(uri)
    try:
        yield engine, db_path
    finally:
        with _engine_lock:
            _engine_cache.pop(uri, None)
        engine.dispose()


def _create_fk_tables(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE fk_parent (id INTEGER PRIMARY KEY)")
        connection.exec_driver_sql(
            "CREATE TABLE fk_child (id INTEGER PRIMARY KEY,"
            " parent_id INTEGER NOT NULL REFERENCES fk_parent (id))"
        )
        connection.exec_driver_sql("INSERT INTO fk_parent (id) VALUES (1)")


def test_every_pooled_connection_keeps_the_setup_after_migrations(
    migrated: tuple[Engine, Path],
) -> None:
    """The connection migrations ran on never returns to the pool with foreign keys off."""
    engine, _ = migrated
    _create_fk_tables(engine)
    # Every connection the pool holds, plus fresh ones; then the same ones reused.
    count = engine.pool.checkedin() + 2
    for _ in range(2):
        with ExitStack() as stack:
            connections = [stack.enter_context(engine.connect()) for _ in range(count)]
            assert [_dbapi_pragmas(c.connection.dbapi_connection) for c in connections] == [
                EXPECTED
            ] * count
            for index, connection in enumerate(connections):
                with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
                    connection.exec_driver_sql(
                        f"INSERT INTO fk_child (id, parent_id) VALUES ({index}, 404)"
                    )
                connection.rollback()


def test_a_failed_migration_does_not_return_its_connection_with_foreign_keys_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A migration that fails after turning foreign keys off leaves no such connection."""
    uri = f"sqlite:///{tmp_path / 'failed.db'}"
    engine = _create_engine(uri)

    def fail_midway(config: Any, _revision: str) -> None:
        config.attributes["connection"].exec_driver_sql("PRAGMA foreign_keys = OFF")
        raise RuntimeError("migration failed midway")

    monkeypatch.setattr(command, "upgrade", fail_midway)
    try:
        with pytest.raises(RuntimeError, match="midway"):
            _run_migrations(engine, uri)
        count = engine.pool.checkedin() + 1
        with ExitStack() as stack:
            connections = [stack.enter_context(engine.connect()) for _ in range(count)]
            readings = [_dbapi_pragmas(c.connection.dbapi_connection) for c in connections]
        assert readings == [EXPECTED] * count
    finally:
        engine.dispose()


@pytest.mark.parametrize("poolclass", [StaticPool, SingletonThreadPool])
def test_migrations_keep_a_single_connection_database_with_foreign_keys_on(
    tmp_path: Path, poolclass: type
) -> None:
    """An in-memory database lives in its one connection: migrations keep it, FKs on."""
    reference_uri = f"sqlite:///{tmp_path / 'reference.db'}"
    reference = create_engine(reference_uri)
    memory = create_engine(
        "sqlite://", poolclass=poolclass, connect_args={"check_same_thread": False}
    )
    try:
        _run_migrations(reference, reference_uri)
        _run_migrations(memory, "sqlite://")
        tables = set(inspect(memory).get_table_names())
        assert tables == set(inspect(reference).get_table_names())
        assert "alembic_version" in tables
        with memory.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        memory.dispose()
        reference.dispose()


def test_managed_sessions_see_the_setup_on_fresh_and_reused_connections(
    migrated: tuple[Engine, Path],
) -> None:
    engine, _ = migrated
    read = make_managed_session_maker(engine)
    write = make_managed_session_maker(engine, immediate=True)
    count = engine.pool.checkedin() + 2
    with ExitStack() as stack:
        sessions = [stack.enter_context(read()) for _ in range(count)]
        assert [_session_pragmas(session) for session in sessions] == [EXPECTED] * count
    for _ in range(count):
        with read() as session:
            assert _session_pragmas(session) == EXPECTED
        with write() as session:
            assert _session_pragmas(session) == EXPECTED
    with shared_read_scope(), read() as session:
        assert _session_pragmas(session) == EXPECTED


def test_managed_sessions_reject_a_foreign_key_violation(
    migrated: tuple[Engine, Path],
) -> None:
    """Every managed session, on every pooled connection, enforces foreign keys."""
    engine, _ = migrated
    _create_fk_tables(engine)
    read = make_managed_session_maker(engine)
    write = make_managed_session_maker(engine, immediate=True)
    count = engine.pool.checkedin() + 2
    with ExitStack() as stack:
        sessions = [stack.enter_context(read()) for _ in range(count)]
        for index, session in enumerate(sessions):
            with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
                session.execute(
                    text("INSERT INTO fk_child (id, parent_id) VALUES (:id, 404)"),
                    {"id": index},
                )
            # Release the write lock the failed insert took before the next session's.
            session.rollback()
    with write() as session:
        with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
            session.execute(text("INSERT INTO fk_child (id, parent_id) VALUES (100, 404)"))
    with write() as session:
        session.execute(text("INSERT INTO fk_child (id, parent_id) VALUES (101, 1)"))
    with engine.connect() as connection:
        rows = connection.exec_driver_sql("SELECT id, parent_id FROM fk_child").all()
    assert [tuple(row) for row in rows] == [(101, 1)]


def _session_pragma_statements(engine: Engine, maker: Any) -> list[str]:
    """PRAGMA statements a plain, an immediate and a shared-scope managed session run."""
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.lstrip().upper().startswith("PRAGMA"):
            statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", record)
    try:
        with maker() as session:
            session.execute(text("SELECT 1"))
        with make_managed_session_maker(engine, immediate=True)() as session:
            session.execute(text("SELECT 1"))
        with shared_read_scope(), maker() as session:
            session.execute(text("SELECT 1"))
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return statements


def test_engines_the_server_builds_run_no_per_session_setup(tmp_path: Path) -> None:
    """Store, conversation and small-pool engines get their PRAGMAs once per connection."""
    uris = [f"sqlite:///{tmp_path / name}.db" for name in ("store", "conversations")]
    store = get_or_create_engine(uris[0])
    conversations = get_or_create_conversation_engine(uris[1])
    small_pool = create_small_pool_engine(uris[0], pool_size=2, pool_timeout=5)
    try:
        for engine in (store, conversations, small_pool):
            assert _session_pragma_statements(engine, make_managed_session_maker(engine)) == []
    finally:
        small_pool.dispose()
        with _engine_lock:
            for uri in uris:
                _engine_cache.pop(uri, None)
        store.dispose()
        conversations.dispose()


@pytest.mark.parametrize("kind", ["file", "memory"])
def test_a_callers_own_engine_still_gets_the_setup_in_every_session(
    tmp_path: Path, kind: str
) -> None:
    """An engine built without ``_create_engine`` gets the PRAGMAs per session, as before."""
    if kind == "file":
        engine = create_engine(f"sqlite:///{tmp_path / 'plain.db'}")
    else:
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
    commits: list[object] = []
    try:
        _create_fk_tables(engine)
        maker = make_managed_session_maker(engine)
        assert (
            _session_pragma_statements(engine, maker)
            == [
                "PRAGMA foreign_keys = ON",
                "PRAGMA busy_timeout = 20000",
            ]
            * 3
        )

        def record_commit(connection: object) -> None:
            commits.append(connection)

        event.listen(engine, "commit", record_commit)
        try:
            with maker() as session:
                session.execute(text("SELECT 1"))
        finally:
            event.remove(engine, "commit", record_commit)
        if kind == "file":
            # The setup statements don't make a read-only session commit.
            assert commits == []
        with maker() as session:
            assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
            assert session.execute(text("PRAGMA busy_timeout")).scalar() == 20000
        with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
            with maker() as session:
                session.execute(text("INSERT INTO fk_child (id, parent_id) VALUES (1, 404)"))
    finally:
        engine.dispose()


@pytest.mark.parametrize("fresh_connection", [False, True], ids=["reused", "fresh"])
def test_a_writer_waits_for_a_held_lock_instead_of_failing(
    migrated: tuple[Engine, Path], fresh_connection: bool
) -> None:
    """``BEGIN IMMEDIATE`` waits out another connection's write lock instead of failing.

    The read-back tests pin the 20 s busy timeout's value; this pins the wait it buys.
    """
    engine, db_path = migrated
    write = make_managed_session_maker(engine, immediate=True)
    with write() as session:
        session.execute(text("CREATE TABLE lock_probe (id INTEGER PRIMARY KEY)"))
    holder = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    with ExitStack() as stack:
        stack.callback(holder.close)
        if fresh_connection:
            # Hold every pooled connection so the writer's checkout opens a new one.
            for _ in range(engine.pool.checkedin()):
                stack.enter_context(engine.connect())
        holder.execute("BEGIN IMMEDIATE")
        release = threading.Timer(HOLD_S, holder.execute, args=("COMMIT",))
        stack.callback(release.cancel)
        started = time.monotonic()
        release.start()
        with write() as session:
            session.execute(text("INSERT INTO lock_probe (id) VALUES (1)"))
        waited = time.monotonic() - started
        release.join()
    assert waited >= HOLD_S * 0.9, f"writer returned after {waited:.2f} s without waiting"
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT id FROM lock_probe").scalars().all() == [1]
