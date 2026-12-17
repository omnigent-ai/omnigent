"""Server databases isolate data and release cached stores at teardown."""

from __future__ import annotations

import contextlib
import gc
import importlib
import sqlite3
import weakref
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import sqlalchemy as sa

from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture(
    params=[
        "omnigent.server.session_pull_requests",
        "omnigent.server.session_journal",
        "omnigent.server.workflows",
        "omnigent.stores.user_settings_store",
    ]
)
def cached_store_module(request: pytest.FixtureRequest) -> ModuleType:
    return importlib.import_module(request.param)


def _open_cached_store(module: ModuleType, uri: str) -> object:
    opener = getattr(module, "open_store", None) or module.open_user_settings_store
    store = opener(SimpleNamespace(storage_location=uri))
    assert store is not None
    return store


@pytest.fixture
def released_store_checks() -> Iterator[list[weakref.ReferenceType[object]]]:
    """Check retained stores after the later-created database fixture has ended."""
    references: list[weakref.ReferenceType[object]] = []
    yield references
    gc.collect()
    assert all(reference() is None for reference in references)


def test_database_teardown_releases_cached_store(
    released_store_checks: list[weakref.ReferenceType[object]],
    db_uri: str,
    _worker_db_uri: str,
    cached_store_module: ModuleType,
) -> None:
    if _worker_db_uri:
        pytest.skip("External database caches are released at worker teardown.")
    store = _open_cached_store(cached_store_module, db_uri)
    released_store_checks.append(weakref.ref(store))


def test_releasing_cached_store_preserves_other_databases(
    db_uri: str, tmp_path: Path, cached_store_module: ModuleType
) -> None:
    other_uri = f"sqlite:///{tmp_path / 'other.db'}"
    try:
        first = _open_cached_store(cached_store_module, db_uri)
        other = _open_cached_store(cached_store_module, other_uri)

        cached_store_module.clear_store_cache(db_uri)

        assert _open_cached_store(cached_store_module, db_uri) is not first
        assert _open_cached_store(cached_store_module, other_uri) is other
    finally:
        cached_store_module.clear_store_cache(other_uri)
        clear_engine_cache()


def test_releasing_pull_request_store_by_conversation_database(
    db_uri: str, tmp_path: Path
) -> None:
    from omnigent.server import session_pull_requests

    other_uri = f"sqlite:///{tmp_path / 'conversations.db'}"
    conversations = SimpleNamespace(
        storage_location=db_uri, conversation_storage_location=other_uri
    )
    try:
        first = session_pull_requests.open_store(conversations)
        assert first is not None

        session_pull_requests.clear_store_cache(other_uri)

        assert session_pull_requests.open_store(conversations) is not first
    finally:
        session_pull_requests.clear_store_cache(other_uri)
        clear_engine_cache()


@pytest.mark.parametrize("copy_number", [0, 1])
def test_server_database_copy_is_isolated(
    db_uri: str, _sqlite_db_template: Path | None, copy_number: int
) -> None:
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name != "sqlite":
        assert _sqlite_db_template is None
        return

    assert _sqlite_db_template is not None
    assert not sa.inspect(engine).has_table("fixture_schema_probe")
    with engine.begin() as connection:
        assert connection.execute(sa.text("SELECT COUNT(*) FROM conversations")).scalar_one() == 0
        connection.execute(sa.text("CREATE TABLE fixture_schema_probe (value INTEGER)"))
    SqlAlchemyConversationStore(db_uri).create_conversation(title=f"copy-{copy_number}")
    with engine.connect() as connection:
        assert connection.execute(sa.text("SELECT COUNT(*) FROM conversations")).scalar_one() == 1
        revision = connection.execute(
            sa.text("SELECT version_num FROM alembic_version")
        ).scalar_one()
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"

    with contextlib.closing(
        sqlite3.connect(f"{_sqlite_db_template.as_uri()}?mode=ro", uri=True)
    ) as seed:
        assert seed.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
        assert seed.execute("SELECT version_num FROM alembic_version").fetchone()[0] == revision
        assert (
            seed.execute(
                "SELECT name FROM sqlite_master WHERE name = 'fixture_schema_probe'"
            ).fetchone()
            is None
        )
