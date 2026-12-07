"""Serialize CockroachDB schema-change DDL across xdist workers.

The migration tests here run Alembic upgrades/downgrades, and each schema
change commits under SERIALIZABLE isolation. CockroachDB's descriptor and
system tables are cluster-wide — shared even across the per-worker test
databases (``omnigent_test_w0``, ``omnigent_test_w1``, …) — so DDL from
parallel workers contends on them and CockroachDB aborts a transaction with
``RETRY_SERIALIZABLE``. The tests invoke migrations directly, so a losing
worker surfaces the abort as a hard failure. Recreate its database after a
failed schema test so later tests do not inherit a partially migrated schema.

Serialize configured CockroachDB migration tests behind a cross-process lock.
SQLite-only migration tests and non-DDL unit tests stay fully parallel. Wait
for the lock before starting the per-test timeout, which still covers setup,
the test, and teardown once the lock is acquired.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

if TYPE_CHECKING:
    from filelock import BaseFileLock

# One lock file per runner; all workers on the host contend on it.
_CRDB_SCHEMA_LOCK = Path(tempfile.gettempdir()) / "omnigent-crdb-schema-ddl.lock"
_CALL_PASSED = pytest.StashKey[bool]()
_SCHEMA_TEST_FAILED = pytest.StashKey[bool]()
_SCHEMA_DB_URI = pytest.StashKey[str]()


def _uses_cockroachdb() -> bool:
    return "cockroachdb" in os.environ.get("OMNIGENT_TEST_DB_URI", "")


def _crdb_schema_lock() -> BaseFileLock:
    """Return this process's one lock object for the lock file.

    Because it is one object, taking it again inside a locked test is free.
    """
    from filelock import FileLock

    return FileLock(str(_CRDB_SCHEMA_LOCK), is_singleton=True)


def _runs_schema_ddl(node: pytest.Item) -> bool:
    """Whether a test changes the configured database's schema."""
    fixtures = getattr(node, "fixturenames", ())
    if "crdb_schema_lock" in fixtures:
        return True
    name = node.path.name
    if not (name.startswith("test_migration") or name == "test_cockroachdb.py"):
        return False
    parameters = getattr(getattr(node, "callspec", None), "params", {})
    # Scheduled-task tests also use scratch databases or request db_uri dynamically.
    return (
        "db_uri" in fixtures
        or "dispatch_migration_engine" in fixtures
        or "previous_revision_engine" in fixtures
        or parameters.get("db_engine") == "configured"
    )


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    if not _uses_cockroachdb() or not _runs_schema_ddl(item):
        yield
        return
    with _crdb_schema_lock():
        yield


def _recreate_crdb_worker_database(uri: str) -> None:
    """Discard a failed migration's schema rather than trying to migrate it back."""
    from omnigent.db.utils import _engine_cache, _engine_lock, get_or_create_engine
    from tests.conftest import _clear_cached_database_stores

    database = make_url(uri).database
    worker = os.environ.get("PYTEST_XDIST_WORKER", "w0")
    if database != f"omnigent_test_{worker}":
        raise ValueError("Schema recovery requires this worker's test database")
    _clear_cached_database_stores(uri)
    with _engine_lock:
        engine = _engine_cache.pop(uri, None)
    if engine is not None:
        engine.dispose()

    admin = create_engine(os.environ["OMNIGENT_TEST_DB_URI"], isolation_level="AUTOCOMMIT")
    try:
        quoted = admin.dialect.identifier_preparer.quote(database)
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {quoted} CASCADE"))
            connection.execute(text(f"CREATE DATABASE {quoted}"))
    finally:
        admin.dispose()
    get_or_create_engine(uri)


@pytest.fixture
def db_uri(db_uri: str, request: pytest.FixtureRequest) -> str:
    """Remember the shared database even when a test requests it dynamically."""
    request.node.stash[_SCHEMA_DB_URI] = db_uri
    return db_uri


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, None, None]:
    uri = item.stash.get(_SCHEMA_DB_URI, "")
    recover = bool(nextitem is not None and uri and _uses_cockroachdb() and _runs_schema_ddl(item))
    failed = item.stash.get(_SCHEMA_TEST_FAILED, False)
    try:
        return (yield)
    except BaseException:
        failed = True
        raise
    finally:
        # Fixture cleanup runs first; the protocol hook still holds the schema lock.
        if recover and failed:
            _recreate_crdb_worker_database(uri)


@pytest.fixture(scope="session")
def crdb_schema_lock() -> AbstractContextManager[object]:
    """Hold the schema lock for DDL that may run outside a locked test.

    A module-scoped fixture's teardown, for example, runs during whichever test
    happens to be last in the module. On other databases this is a no-op.
    """
    return _crdb_schema_lock() if _uses_cockroachdb() else contextlib.nullcontext()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, Any, None]:
    outcome = yield
    report = outcome.get_result()
    if report.when == "setup" or report.failed:
        item.stash[_SCHEMA_TEST_FAILED] = report.failed
    if report.when == "call":
        item.stash[_CALL_PASSED] = report.passed


@pytest.fixture()
def did_test_pass(request: pytest.FixtureRequest) -> Callable[[], bool]:
    """Return a check that a fixture can run in its teardown to see whether the test passed."""
    return lambda: request.node.stash.get(_CALL_PASSED, False)


@pytest.fixture()
def record_terminators(monkeypatch: pytest.MonkeyPatch) -> Callable[[Engine], list[str]]:
    """Record every COMMIT/ROLLBACK an engine sends, including pool resets."""

    def _record(engine: Engine) -> list[str]:
        terminators: list[str] = []
        dialect = engine.dialect
        real_commit, real_rollback = dialect.do_commit, dialect.do_rollback

        def _commit(dbapi_connection: Any) -> None:
            terminators.append("COMMIT")
            real_commit(dbapi_connection)

        def _rollback(dbapi_connection: Any) -> None:
            terminators.append("ROLLBACK")
            real_rollback(dbapi_connection)

        monkeypatch.setattr(dialect, "do_commit", _commit)
        monkeypatch.setattr(dialect, "do_rollback", _rollback)
        return terminators

    return _record
