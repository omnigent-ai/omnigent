"""Database tests retain the cold schema initialization path."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from omnigent.db import utils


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
