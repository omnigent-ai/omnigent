"""Serialize CockroachDB schema-change DDL across xdist workers.

The migration tests here run Alembic upgrades/downgrades, and each schema
change commits under SERIALIZABLE isolation. CockroachDB's descriptor and
system tables are cluster-wide — shared even across the per-worker test
databases (``omnigent_test_w0``, ``omnigent_test_w1``, …) — so DDL from
parallel workers contends on them and CockroachDB aborts a transaction with
``RETRY_SERIALIZABLE``. The tests invoke migrations directly, bypassing the
product's serialization-retry path, so a losing worker surfaces the abort as
a hard failure — a different migration test each run.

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
from sqlalchemy import Engine

if TYPE_CHECKING:
    from filelock import BaseFileLock

# One lock file per runner; all workers on the host contend on it.
_CRDB_SCHEMA_LOCK = Path(tempfile.gettempdir()) / "omnigent-crdb-schema-ddl.lock"
_CALL_PASSED = pytest.StashKey[bool]()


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
    name = node.path.name
    if not (name.startswith("test_migration") or name == "test_cockroachdb.py"):
        return False
    fixtures = getattr(node, "fixturenames", ())
    parameters = getattr(getattr(node, "callspec", None), "params", {})
    # Scheduled-task tests also use scratch databases or request db_uri dynamically.
    return (
        "db_uri" in fixtures
        or "dispatch_migration_engine" in fixtures
        or "previous_revision_engine" in fixtures
        or parameters.get("db_engine") == "configured"
    )


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark the schema-DDL tests so CI can run them in a lane of their own."""
    if not _uses_cockroachdb():
        return
    for item in items:
        if _runs_schema_ddl(item):
            item.add_marker(pytest.mark.crdb_schema_ddl)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    if _uses_cockroachdb():
        from tests._helpers.crdb_schema_template import (
            template_bootstrap_is_active,
            wait_for_schema_template,
        )

        # Wait before the schema lock: bootstrap holds that lock while it runs.
        if template_bootstrap_is_active():
            wait_for_schema_template(os.environ["OMNIGENT_TEST_DB_URI"])
    if not _uses_cockroachdb() or not _runs_schema_ddl(item):
        yield
        return
    with _crdb_schema_lock():
        yield


@pytest.fixture(autouse=True)
def _reuse_migrated_sqlite_schema() -> None:
    """Run every migration for real here, instead of copying a migrated schema."""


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
