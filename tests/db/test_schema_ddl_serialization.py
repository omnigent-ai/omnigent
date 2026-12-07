"""CockroachDB schema locks protect live DDL without consuming test timeouts."""

from contextlib import AbstractContextManager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from filelock import FileLock, Timeout

from tests.db import conftest as schema_fixtures

pytest_plugins = ["pytester"]


@pytest.mark.parametrize(
    ("name", "fixtures", "parameters", "expected"),
    [
        ("test_cockroachdb.py", ["db_uri"], {}, True),
        ("test_migration_workflows.py", ["db_uri"], {}, True),
        ("test_migration_scheduled_tasks.py", ["dispatch_migration_engine"], {}, True),
        ("test_migration_scheduled_tasks.py", ["db_engine"], {"db_engine": "configured"}, True),
        ("test_migration_scheduled_tasks.py", ["db_engine"], {"db_engine": "migration"}, False),
        ("test_migration_scheduled_tasks.py", ["db_engine"], {"db_engine": "metadata"}, False),
        ("test_migration_workspace_id.py", ["db_engine"], {}, False),
        ("test_migration_agents_session_id.py", ["db_engine"], {}, False),
        ("test_migration_preferences.py", ["migration_engine"], {}, False),
        ("test_crdb_core.py", ["db_uri"], {}, False),
        ("test_schema_ddl_serialization.py", ["crdb_schema_lock"], {}, True),
    ],
)
def test_schema_ddl_selection(
    name: str, fixtures: list[str], parameters: dict[str, str], expected: bool
) -> None:
    item = Mock(
        path=Path(name), fixturenames=fixtures, callspec=SimpleNamespace(params=parameters)
    )
    assert schema_fixtures._runs_schema_ddl(item) is expected


@pytest.mark.parametrize("protocol_error", [False, True])
def test_schema_lock_is_released_after_protocol(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, protocol_error: bool
) -> None:
    monkeypatch.setenv("OMNIGENT_TEST_DB_URI", "cockroachdb://localhost/database")
    lock_path = tmp_path / "schema.lock"
    monkeypatch.setattr(schema_fixtures, "_CRDB_SCHEMA_LOCK", lock_path)
    item = Mock(path=Path("test_migration_example.py"), fixturenames=["db_uri"], callspec=None)
    protocol = schema_fixtures.pytest_runtest_protocol(item)
    next(protocol)
    with pytest.raises(Timeout), FileLock(lock_path, timeout=0):
        pass
    if protocol_error:
        with pytest.raises(RuntimeError, match="protocol failed"):
            protocol.throw(RuntimeError("protocol failed"))
    else:
        with pytest.raises(StopIteration):
            next(protocol)
    with FileLock(lock_path, timeout=0):
        pass


def test_schema_lock_can_be_taken_again_inside_a_locked_test(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_TEST_DB_URI", "cockroachdb://localhost/database")
    lock_path = tmp_path / "schema.lock"
    monkeypatch.setattr(schema_fixtures, "_CRDB_SCHEMA_LOCK", lock_path)
    item = Mock(path=Path("test_migration_example.py"), fixturenames=["db_uri"], callspec=None)
    protocol = schema_fixtures.pytest_runtest_protocol(item)
    next(protocol)
    # A second lock object would wait for the hook's lock; the shared one is taken at once.
    with schema_fixtures._crdb_schema_lock().acquire(timeout=0):
        pass
    # Releasing the inner hold leaves the hook's hold in place.
    with pytest.raises(Timeout), FileLock(lock_path, timeout=0):
        pass
    with pytest.raises(StopIteration):
        next(protocol)
    with FileLock(lock_path, timeout=0):
        pass


def test_fixture_teardown_sees_whether_the_test_passed(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    pytester.makeini("[pytest]\n")
    pytester.makeconftest("""
from pathlib import Path

import pytest

pytest_plugins = ["tests.db.conftest"]

@pytest.fixture
def record_outcome(request, did_test_pass):
    yield
    with Path(__file__).with_name("outcomes.txt").open("a") as outcomes:
        outcomes.write(f"{request.node.name} {did_test_pass()}\\n")
""")
    pytester.makepyfile(
        test_outcomes="""
import pytest

def test_passes(record_outcome):
    pass

def test_fails(record_outcome):
    assert False

def test_skips(record_outcome):
    pytest.skip("skipped inside the test")
"""
    )
    pytester.runpytest_subprocess("-q").assert_outcomes(passed=1, failed=1, skipped=1)
    assert (pytester.path / "outcomes.txt").read_text().splitlines() == [
        "test_passes True",
        "test_fails False",
        "test_skips False",
    ]


@pytest.mark.parametrize("explicit_lock", [False, True])
def test_schema_lock_wraps_timeout_timer(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, explicit_lock: bool
) -> None:
    monkeypatch.setenv("OMNIGENT_TEST_DB_URI", "cockroachdb://localhost/database")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    pytester.makeini("[pytest]\n")
    pytester.makeconftest("""
from pathlib import Path

import pytest
from filelock import FileLock, Timeout

from tests.db import conftest as schema_fixtures

pytest_plugins = ["tests.db.conftest"]
schema_fixtures._CRDB_SCHEMA_LOCK = Path(__file__).with_suffix(".lock")

def assert_schema_locked():
    with pytest.raises(Timeout), FileLock(schema_fixtures._CRDB_SCHEMA_LOCK, timeout=0):
        pass

@pytest.hookimpl(tryfirst=True)
def pytest_timeout_set_timer(item, settings):
    assert_schema_locked()

@pytest.hookimpl(tryfirst=True)
def pytest_timeout_cancel_timer(item):
    assert_schema_locked()

@pytest.fixture
def db_uri():
    assert_schema_locked()
    return "sqlite://"

def pytest_sessionfinish():
    with FileLock(schema_fixtures._CRDB_SCHEMA_LOCK, timeout=0):
        pass
""")
    filename = "test_explicit_schema_lock" if explicit_lock else "test_migration_example"
    fixture = "crdb_schema_lock" if explicit_lock else "db_uri"
    pytester.makepyfile(**{filename: f"def test_configured_schema({fixture}):\n    pass\n"})
    pytester.runpytest_subprocess("-p", "pytest_timeout", "--timeout=1", "-q").assert_outcomes(
        passed=1
    )


def test_schema_recovery_rejects_another_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    with pytest.raises(ValueError, match="this worker's test database"):
        schema_fixtures._recreate_crdb_worker_database("cockroachdb://localhost/omnigent_test_gw1")


@pytest.mark.parametrize("database", ["cockroachdb", "sqlite"])
def test_failed_schema_tests_recover_after_cleanup_under_the_lock(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, database: str
) -> None:
    monkeypatch.setenv("OMNIGENT_TEST_DB_URI", f"{database}://localhost/database")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    pytester.makeini("[pytest]\n")
    pytester.makepyfile(
        database_fixtures="""
import pytest

@pytest.fixture
def db_uri():
    return "worker-uri"
"""
    )
    pytester.makeconftest("""
from pathlib import Path

import pytest
from filelock import FileLock, Timeout

from tests.db import conftest as schema_fixtures

pytest_plugins = ["database_fixtures", "tests.db.conftest"]
schema_fixtures._CRDB_SCHEMA_LOCK = Path(__file__).with_suffix(".lock")
cleaned = []

@pytest.fixture(autouse=True)
def cleanup(request):
    yield
    cleaned.append(request.node.name)

@pytest.fixture
def broken_setup(db_uri):
    raise RuntimeError("setup failed")

@pytest.fixture
def broken_teardown(db_uri):
    yield
    raise RuntimeError("teardown failed")

def recover(uri):
    assert uri == "worker-uri"
    with pytest.raises(Timeout), FileLock(schema_fixtures._CRDB_SCHEMA_LOCK, timeout=0):
        pass
    with Path("recovered.txt").open("a") as recovered:
        recovered.write(cleaned[-1] + "\\n")

schema_fixtures._recreate_crdb_worker_database = recover
""")
    pytester.makepyfile(
        test_aaa_ordinary="""
def test_non_ddl_failure(db_uri):
    assert False
""",
        test_migration_example="""
import pytest

def test_passes(db_uri):
    pass

def test_call_fails(db_uri):
    assert False

def test_setup_fails(broken_setup, db_uri):
    pass

def test_teardown_fails(broken_teardown, db_uri):
    pass

def test_skips(db_uri):
    pytest.skip("not a failure")

@pytest.mark.parametrize("db_engine", ["configured"])
def test_dynamic_database(db_engine, request):
    request.getfixturevalue("db_uri")
    assert False

def test_last_failure(db_uri):
    assert False
""",
    )
    pytester.runpytest_subprocess("-q").assert_outcomes(passed=2, failed=4, skipped=1, errors=2)
    recovered = pytester.path / "recovered.txt"
    if database == "cockroachdb":
        assert recovered.read_text().splitlines() == [
            "test_call_fails",
            "test_setup_fails",
            "test_teardown_fails",
            "test_dynamic_database[configured]",
        ]
    else:
        assert not recovered.exists()


def test_crdb_commit_failure_does_not_poison_the_next_test(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    crdb_schema_lock: AbstractContextManager[object],
) -> None:
    if not schema_fixtures._uses_cockroachdb():
        pytest.skip("requires the configured CockroachDB test database")

    from omnigent.db.utils import (
        _get_current_db_revision,
        _get_head_db_revision,
        get_or_create_engine,
    )

    uri = request.getfixturevalue("db_uri")
    engine = get_or_create_engine(uri)
    monkeypatch.setenv("SCHEMA_RECOVERY_DB_URI", uri)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    pytester.makeini("[pytest]\n")
    pytester.makeconftest("""
import os
from pathlib import Path

import pytest

from tests.db import conftest as schema_fixtures

pytest_plugins = ["tests.conftest", "tests.db.conftest"]
# The parent holds the cluster-wide lock throughout the child run.
schema_fixtures._CRDB_SCHEMA_LOCK = Path(__file__).with_suffix(".lock")

@pytest.fixture(scope="session")
def _worker_db_uri():
    return os.environ["SCHEMA_RECOVERY_DB_URI"]
""")
    pytester.makepyfile(
        test_migration_recovery="""
import sqlalchemy as sa

from omnigent.db.utils import (
    _get_current_db_revision, _get_head_db_revision, get_or_create_engine,
)
from tests.db.test_migration_compress_inference_snapshot import _migrate, _PREVIOUS


def test_failed_downgrade(db_uri, monkeypatch):
    engine = get_or_create_engine(db_uri)
    armed = False

    @sa.event.listens_for(engine, "before_cursor_execute")
    def arm_failure(conn, cursor, statement, parameters, context, executemany):
        nonlocal armed
        if "ADD COLUMN _inference_snapshot_text" in statement:
            armed = True

    original_commit = engine.dialect.do_commit

    def fail_commit(connection):
        if armed:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT crdb_internal.force_retry('10s')")
            except Exception:
                connection.rollback()
                raise
        original_commit(connection)

    monkeypatch.setattr(engine.dialect, "do_commit", fail_commit)
    try:
        _migrate(engine, _PREVIOUS, downgrade=True)
    finally:
        sa.event.remove(engine, "before_cursor_execute", arm_failure)


def test_next_test_has_a_clean_head_schema(db_uri):
    engine = get_or_create_engine(db_uri)
    assert _get_current_db_revision(engine) == _get_head_db_revision(db_uri)
    columns = {column["name"]: column["type"] for column in sa.inspect(engine).get_columns(
        "omnigent_conversation_metadata"
    )}
    assert isinstance(columns["inference_snapshot"], sa.LargeBinary)
    assert not any(name.startswith("_inference_snapshot") for name in columns)
"""
    )
    try:
        result = pytester.runpytest_subprocess(
            "-p", "pytest_playwright_visual_snapshot.plugin", "-q", timeout=240
        )
        result.assert_outcomes(failed=1, passed=1)
        result.stdout.fnmatch_lines(["*SerializationFailure*", "*bind.commit()*"])
    finally:
        # The child replaced the database; reconnect the parent's pool to its new ID.
        engine.dispose()
    assert _get_current_db_revision(engine) == _get_head_db_revision(uri)
