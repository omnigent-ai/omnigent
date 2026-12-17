"""Database fixtures preserve schema initialization and transaction isolation."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from omnigent.db import utils
from tests import conftest as database_fixtures


def test_default_database_fixture_runs_migrations(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _worker_db_uri: str,
    _sqlite_db_template: Path | None,
) -> None:
    assert _sqlite_db_template is None
    if _worker_db_uri:
        assert request.getfixturevalue("db_uri") == _worker_db_uri
        return

    migrated = []
    original = utils._run_migrations

    def record_migration(engine: Engine, uri: str) -> None:
        migrated.append(uri)
        original(engine, uri)

    monkeypatch.setattr(utils, "_run_migrations", record_migration)
    uri = request.getfixturevalue("db_uri")
    assert migrated == [uri]


@pytest.mark.parametrize(
    ("failure_phase", "sqlstate", "persistent", "expected_attempts"),
    [
        pytest.param("statement", "40001", False, 2, id="statement-retry"),
        pytest.param("commit", "40001", False, 2, id="commit-retry"),
        pytest.param("statement", "40001", True, 4, id="exhausted"),
        pytest.param("statement", "23505", False, 1, id="unrelated-error"),
    ],
)
def test_worker_database_cleanup_replays_only_serialization_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_phase: str,
    sqlstate: str,
    persistent: bool,
    expected_attempts: int,
) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'cleanup.db'}")
    with engine.begin() as connection:
        for table in ("alembic_version", "first", "second"):
            connection.execute(sa.text(f'CREATE TABLE "{table}" (value INTEGER)'))
            connection.execute(sa.text(f'INSERT INTO "{table}" VALUES (1)'))

    # SQLite supplies real commit/rollback; only retry classification uses CRDB.
    monkeypatch.setattr(engine.dialect, "name", "cockroachdb")
    monkeypatch.setattr(database_fixtures, "get_or_create_engine", lambda uri: engine)
    worker_uri = "cockroachdb://db.example.test/test"
    first_table_counts: list[int] = []
    failure_count = 0

    class DatabaseFailure(Exception):
        sqlstate: str

    def fail_transaction(phase: str) -> None:
        nonlocal failure_count
        if phase == failure_phase and (persistent or not failure_count):
            failure_count += 1
            error = DatabaseFailure("injected cleanup failure")
            error.sqlstate = sqlstate
            raise sa.exc.OperationalError(None, None, error)

    @sa.event.listens_for(engine, "before_cursor_execute")
    def before_execute(connection, cursor, statement, parameters, context, executemany):
        if statement == 'DELETE FROM "first"':
            first_table_counts.append(
                connection.exec_driver_sql('SELECT COUNT(*) FROM "first"').scalar_one()
            )
        elif statement == 'DELETE FROM "second"':
            fail_transaction("statement")

    @sa.event.listens_for(engine, "commit")
    def before_commit(connection):
        fail_transaction("commit")

    cleanup = database_fixtures.db_uri.__wrapped__(tmp_path, worker_uri, None)
    should_fail = persistent or sqlstate != "40001"
    try:
        if should_fail:
            with pytest.raises(sa.exc.OperationalError, match="injected cleanup failure"):
                next(cleanup)
        else:
            assert next(cleanup) == worker_uri

        assert first_table_counts == [1] * expected_attempts
        with engine.connect() as connection:
            for table in ("first", "second"):
                assert connection.execute(
                    sa.text(f'SELECT COUNT(*) FROM "{table}"')
                ).scalar_one() == (1 if should_fail else 0)
            assert (
                connection.execute(sa.text('SELECT COUNT(*) FROM "alembic_version"')).scalar_one()
                == 1
            )
    finally:
        cleanup.close()
        engine.dispose()


@pytest.mark.parametrize("failure_point", ["delete", "commit"])
@pytest.mark.parametrize("sqlstate,failures", [("40001", 1), ("40001", 4), ("42P01", 1)])
def test_worker_cleanup_replays_only_serialization_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
    sqlstate: str,
    failures: int,
) -> None:
    import sqlalchemy as sa
    from sqlalchemy.exc import OperationalError

    from tests import conftest

    class DatabaseFailure(Exception):
        pass

    original_error = DatabaseFailure("transaction failed")
    original_error.sqlstate = sqlstate
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'cleanup.db'}")
    with engine.begin() as connection:
        for table in ("a", "b", "alembic_version"):
            connection.exec_driver_sql(f"CREATE TABLE {table} (value INTEGER)")
            connection.exec_driver_sql(f"INSERT INTO {table} VALUES (1)")

    monkeypatch.setattr(engine.dialect, "name", "cockroachdb")
    monkeypatch.setattr(conftest, "get_or_create_engine", lambda uri: engine)
    attempts = 0
    rows_at_start: list[int] = []
    real_commit = engine.dialect.do_commit

    def fail() -> None:
        if attempts <= failures:
            raise OperationalError(None, None, original_error)

    @sa.event.listens_for(engine, "before_cursor_execute")
    def before_execute(connection, cursor, statement, parameters, context, executemany):
        nonlocal attempts
        if statement == 'DELETE FROM "a"':
            attempts += 1
            cursor.execute("SELECT COUNT(*) FROM a")
            rows_at_start.append(cursor.fetchone()[0])
        if failure_point == "delete" and statement == 'DELETE FROM "b"':
            fail()

    def commit(connection) -> None:
        if failure_point == "commit":
            fail()
        real_commit(connection)

    monkeypatch.setattr(engine.dialect, "do_commit", commit)
    fixture = conftest.db_uri.__wrapped__(tmp_path, "test-uri", None)
    try:
        if sqlstate != "40001" or failures == 4:
            with pytest.raises(OperationalError) as error:
                next(fixture)
            assert error.value.orig is original_error
        else:
            assert next(fixture) == "test-uri"
        expected_attempts = min(failures + 1, 4) if sqlstate == "40001" else 1
        assert attempts == expected_attempts
        assert rows_at_start == [1] * expected_attempts
        with engine.connect() as connection:
            expected_rows = 0 if sqlstate == "40001" and failures == 1 else 1
            for table in ("a", "b"):
                assert (
                    connection.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").scalar_one()
                    == expected_rows
                )
            assert (
                connection.exec_driver_sql("SELECT COUNT(*) FROM alembic_version").scalar_one()
                == 1
            )
    finally:
        fixture.close()
        engine.dispose()
