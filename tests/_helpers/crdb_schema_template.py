"""Clone a once-bootstrapped CockroachDB schema into per-worker test databases."""

from __future__ import annotations

import os
import re
import tempfile
import threading
from pathlib import Path

import sqlalchemy as sa
from filelock import FileLock, Timeout
from packaging.version import Version
from sqlalchemy.engine import Engine, make_url

from omnigent.db.cockroachdb import _CRDB_BOOTSTRAP_MARKER_TABLE, _crdb_server_version
from omnigent.db.utils import (
    _engine_cache,
    _engine_lock,
    _get_current_db_revision,
    _get_head_db_revision,
    get_or_create_engine,
)

TEMPLATE_DATABASE = "omnigent_schema_template"
_READY_TIMEOUT_SECONDS = 180.0
_LOCK_PATH = Path(tempfile.gettempdir()) / "omnigent-crdb-schema-template.lock"
_READY_PATH = Path(tempfile.gettempdir()) / "omnigent-crdb-schema-template.ready"
_bootstrap_thread: threading.Thread | None = None
_bootstrap_error: Exception | None = None
_bootstrap_lock = threading.Lock()


def is_cockroach_test_uri(base_uri: str) -> bool:
    return "cockroachdb" in base_uri


def _database_uri(base_uri: str, database: str) -> str:
    return make_url(base_uri).set(database=database).render_as_string(hide_password=False)


def _admin_engine(base_uri: str) -> Engine:
    return sa.create_engine(base_uri, isolation_level="AUTOCOMMIT")


def schema_template_is_ready(base_uri: str) -> bool:
    """Return whether the template database is bootstrapped to Alembic head."""
    admin = _admin_engine(base_uri)
    try:
        with admin.connect() as conn:
            exists = conn.execute(
                sa.text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": TEMPLATE_DATABASE},
            ).scalar()
        if not exists:
            return False
    finally:
        admin.dispose()

    engine = sa.create_engine(_database_uri(base_uri, TEMPLATE_DATABASE))
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        if "alembic_version" not in tables or _CRDB_BOOTSTRAP_MARKER_TABLE in tables:
            return False
        head = _get_head_db_revision(_database_uri(base_uri, TEMPLATE_DATABASE))
        return _get_current_db_revision(engine) == head
    finally:
        engine.dispose()


def bootstrap_schema_template(base_uri: str) -> None:
    """Create the template database and run the real CockroachDB schema bootstrap."""
    quoted = sa.create_engine(base_uri).dialect.identifier_preparer.quote(TEMPLATE_DATABASE)
    admin = _admin_engine(base_uri)
    try:
        with admin.connect() as conn:
            conn.execute(sa.text(f"DROP DATABASE IF EXISTS {quoted} CASCADE"))
            conn.execute(sa.text(f"CREATE DATABASE {quoted}"))
    finally:
        admin.dispose()

    template_uri = _database_uri(base_uri, TEMPLATE_DATABASE)
    engine = get_or_create_engine(template_uri)
    engine.dispose()
    with _engine_lock:
        _engine_cache.pop(template_uri, None)
    if not schema_template_is_ready(base_uri):
        raise RuntimeError("CockroachDB schema template bootstrap did not reach head.")


def _template_run_is_ready() -> bool:
    return _READY_PATH.exists()


def _clear_template_run() -> None:
    _READY_PATH.unlink(missing_ok=True)


def _mark_template_run_ready() -> None:
    _READY_PATH.write_text("ready\n", encoding="utf-8")


def _bootstrap_template_under_schema_lock(base_uri: str) -> None:
    """Bootstrap while holding the cluster DDL lock used by migration tests."""
    from tests.db.conftest import _crdb_schema_lock

    with _crdb_schema_lock():
        bootstrap_schema_template(base_uri)
    if not schema_template_is_ready(base_uri):
        raise RuntimeError("CockroachDB schema template bootstrap did not reach head.")
    _mark_template_run_ready()


def _ensure_template_locked(base_uri: str) -> None:
    if _bootstrap_error is not None:
        raise RuntimeError("CockroachDB schema template bootstrap failed.") from _bootstrap_error
    if _template_run_is_ready():
        return
    _bootstrap_template_under_schema_lock(base_uri)


def template_bootstrap_is_active() -> bool:
    """Whether this pytest run is a CockroachDB run that bootstraps a template."""
    return os.environ.get("OMNIGENT_CRDB_SCHEMA_TEMPLATE") == "1"


def start_schema_template_bootstrap(base_uri: str) -> None:
    """Begin template bootstrap in the background so it can overlap collection."""
    global _bootstrap_thread
    if not is_cockroach_test_uri(base_uri):
        return
    with _bootstrap_lock:
        if _bootstrap_thread is not None:
            return
        # A previous local run may have left a ready marker and template behind.
        with FileLock(str(_LOCK_PATH)):
            _clear_template_run()

        def run() -> None:
            global _bootstrap_error
            try:
                with FileLock(str(_LOCK_PATH)):
                    _ensure_template_locked(base_uri)
            except Exception as exc:
                _bootstrap_error = exc

        _bootstrap_thread = threading.Thread(target=run, name="crdb-schema-template", daemon=True)
        _bootstrap_thread.start()


def wait_for_schema_template(base_uri: str) -> None:
    """Block until this run's template schema is ready, bootstrapping it if needed."""
    if _bootstrap_error is not None:
        raise RuntimeError("CockroachDB schema template bootstrap failed.") from _bootstrap_error
    if _template_run_is_ready():
        return
    lock = FileLock(str(_LOCK_PATH))
    try:
        lock.acquire(timeout=_READY_TIMEOUT_SECONDS)
    except Timeout as exc:
        raise TimeoutError(
            f"CockroachDB schema template was not ready within {_READY_TIMEOUT_SECONDS:.0f}s."
        ) from exc
    try:
        _ensure_template_locked(base_uri)
    finally:
        lock.release()


_CREATE_TABLE_NAME = re.compile(r"CREATE TABLE (?:public\.)?(\S+)")
_UNIQUE_INDEX_LINE = re.compile(r"^\s*UNIQUE INDEX (\S+) \((.+)\)(?:,)?\s*$")


def _split_create_table_unique_indexes(statement: str) -> tuple[str, list[str]]:
    """Keep unique indexes as separate CREATE statements, matching bootstrap."""
    match = _CREATE_TABLE_NAME.search(statement)
    if match is None:
        return statement, []
    table = match.group(1)
    kept: list[str] = []
    unique_indexes: list[str] = []
    for line in statement.splitlines():
        unique = _UNIQUE_INDEX_LINE.match(line)
        if unique is None:
            kept.append(line)
            continue
        unique_indexes.append(
            f"CREATE UNIQUE INDEX {unique.group(1)} ON {table} ({unique.group(2)})"
        )
    for index in range(len(kept) - 1, -1, -1):
        stripped = kept[index].rstrip()
        if stripped in {")", ");"}:
            continue
        if stripped.endswith(","):
            kept[index] = stripped[:-1]
        break
    return "\n".join(kept), unique_indexes


def clone_schema_template(base_uri: str, database: str) -> None:
    """Replace *database* with a copy of the bootstrapped template schema."""
    wait_for_schema_template(base_uri)
    source = sa.create_engine(_database_uri(base_uri, TEMPLATE_DATABASE))
    try:
        with source.connect() as conn:
            creates = [
                str(row[0]) for row in conn.execute(sa.text("SHOW CREATE ALL TABLES")).fetchall()
            ]
            versions = list(
                conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars()
            )
    finally:
        source.dispose()

    quote = sa.create_engine(base_uri).dialect.identifier_preparer.quote
    admin = _admin_engine(base_uri)
    try:
        with admin.connect() as conn:
            conn.execute(sa.text(f"DROP DATABASE IF EXISTS {quote(database)} CASCADE"))
            conn.execute(sa.text(f"CREATE DATABASE {quote(database)}"))
    finally:
        admin.dispose()

    destination = sa.create_engine(_database_uri(base_uri, database), isolation_level="AUTOCOMMIT")
    try:
        with destination.connect() as conn:
            if _crdb_server_version(destination) >= Version("24.1"):
                conn.execute(sa.text("SET autocommit_before_ddl = true"))
            unique_indexes: list[str] = []
            for statement in creates:
                create_table, table_uniques = _split_create_table_unique_indexes(statement)
                conn.execute(sa.text(create_table))
                unique_indexes.extend(table_uniques)
            for statement in unique_indexes:
                conn.execute(sa.text(statement))
            for version in versions:
                conn.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES (:version)"),
                    {"version": version},
                )
    finally:
        destination.dispose()


def start_schema_template_bootstrap_from_env() -> None:
    """Start template bootstrap when the process is the pytest controller."""
    base_uri = os.environ.get("OMNIGENT_TEST_DB_URI", "")
    if not is_cockroach_test_uri(base_uri):
        return
    # Mark the run before workers start so later URI overrides cannot trigger bootstrap.
    os.environ["OMNIGENT_CRDB_SCHEMA_TEMPLATE"] = "1"
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return
    start_schema_template_bootstrap(base_uri)
