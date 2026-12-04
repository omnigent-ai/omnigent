"""The thread pool ``asyncio.to_thread`` runs on is sized for the server's database."""

from __future__ import annotations

import asyncio
import threading

import pytest

from omnigent.server.thread_pool import (
    DEFAULT_SERVER_THREADS,
    SERVER_THREADS_ENV,
    install_default_executor,
    server_thread_count,
)


@pytest.mark.parametrize(
    ("database_uri", "configured", "expected"),
    [
        ("postgresql+psycopg://user@db.example.com/app", None, DEFAULT_SERVER_THREADS),
        ("mysql+pymysql://user@db.example.com/app", None, DEFAULT_SERVER_THREADS),
        ("sqlite:////tmp/app.db", None, None),
        (None, None, None),
        (object(), None, None),
        ("postgresql+psycopg://user@db.example.com/app", "12", 12),
        ("sqlite:////tmp/app.db", "12", 12),
        ("postgresql+psycopg://user@db.example.com/app", "0", 1),
        ("postgresql+psycopg://user@db.example.com/app", "many", DEFAULT_SERVER_THREADS),
    ],
)
def test_the_pool_size_follows_the_database_and_the_setting(
    monkeypatch: pytest.MonkeyPatch,
    database_uri: object,
    configured: str | None,
    expected: int | None,
) -> None:
    if configured is None:
        monkeypatch.delenv(SERVER_THREADS_ENV, raising=False)
    else:
        monkeypatch.setenv(SERVER_THREADS_ENV, configured)
    assert server_thread_count(database_uri) == expected


def test_to_thread_work_runs_on_the_installed_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """``asyncio.to_thread`` uses the installed executor, not Python's small default."""
    monkeypatch.setenv(SERVER_THREADS_ENV, "3")

    async def run() -> tuple[str, int]:
        executor = install_default_executor(
            asyncio.get_running_loop(), "postgresql://db.example.com/app"
        )
        assert executor is not None
        try:
            name = await asyncio.to_thread(lambda: threading.current_thread().name)
            return name, executor._max_workers
        finally:
            executor.shutdown(wait=False)

    name, workers = asyncio.run(run())
    assert name.startswith("omnigent-io")
    assert workers == 3


def test_sqlite_keeps_the_default_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SERVER_THREADS_ENV, raising=False)

    async def run() -> tuple[object, str]:
        installed = install_default_executor(asyncio.get_running_loop(), "sqlite:////tmp/app.db")
        name = await asyncio.to_thread(lambda: threading.current_thread().name)
        return installed, name

    installed, name = asyncio.run(run())
    assert installed is None
    assert not name.startswith("omnigent-io")
