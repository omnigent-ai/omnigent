"""Fixtures for the invariant suites."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pytest

from omnigent.db.utils import _engine_cache, _engine_lock, get_or_create_engine


@pytest.fixture(scope="session")
def _sqlite_db_template(
    tmp_path_factory: pytest.TempPathFactory, _worker_db_uri: str
) -> Path | None:
    """Migrate once per worker; the root ``db_uri`` fixture copies this for each test."""
    if _worker_db_uri:
        return None
    directory = tmp_path_factory.mktemp("invariants-db-template")
    source = directory / "source.db"
    template = directory / "empty.db"
    uri = f"sqlite:///{source}"
    engine = get_or_create_engine(uri)
    try:
        # SQLite backup includes committed WAL contents without copying sidecars.
        with (
            contextlib.closing(sqlite3.connect(source)) as src,
            contextlib.closing(sqlite3.connect(template)) as dst,
        ):
            src.backup(dst)
    finally:
        with _engine_lock:
            _engine_cache.pop(uri, None)
        engine.dispose()
    return template
