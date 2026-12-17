"""Sizing and installing the server's asyncio default executor."""

from __future__ import annotations

import asyncio
import threading

import pytest
import uvicorn
import uvicorn.server

from omnigent.server import default_executor
from omnigent.server.default_executor import (
    SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR,
    install_server_default_executor,
    server_threadpool_max_workers,
)
from omnigent.server.graceful_shutdown import ShutdownSignalingServer

_POSTGRES = "postgresql+psycopg://user@db.example.com/omnigent"


@pytest.fixture(autouse=True)
def _no_pool_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR,
        "OMNIGENT_DB_POOL_SIZE",
        "OMNIGENT_DB_MAX_OVERFLOW",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("db_uri", "pool_env", "expected"),
    [
        # 200 + 20 connections, plus 32 for work that holds none.
        (_POSTGRES, {}, 252),
        ("mysql+pymysql://user@db.example.com/omnigent", {}, 252),
        # SQLite's pool is 15 + 25.
        ("sqlite:///omnigent.db", {}, 72),
        (_POSTGRES, {"OMNIGENT_DB_POOL_SIZE": "50", "OMNIGENT_DB_MAX_OVERFLOW": "10"}, 92),
        # A small pool still leaves Python's 32 for everything else.
        (_POSTGRES, {"OMNIGENT_DB_POOL_SIZE": "1", "OMNIGENT_DB_MAX_OVERFLOW": "0"}, 33),
        # Unbounded pools fall back to the default budget.
        (_POSTGRES, {"OMNIGENT_DB_POOL_SIZE": "0"}, 252),
        (_POSTGRES, {"OMNIGENT_DB_MAX_OVERFLOW": "-1"}, 252),
        # The pool settings don't apply to SQLite, so neither do they here.
        ("sqlite:///omnigent.db", {"OMNIGENT_DB_POOL_SIZE": "500"}, 72),
    ],
)
def test_executor_size_follows_the_connection_budget(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, pool_env: dict[str, str], expected: int
) -> None:
    for name, value in pool_env.items():
        monkeypatch.setenv(name, value)

    assert server_threadpool_max_workers(db_uri) == expected


def test_executor_size_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR, "32")
    monkeypatch.setenv("OMNIGENT_DB_POOL_SIZE", "500")

    assert server_threadpool_max_workers(_POSTGRES) == 32


def test_blank_override_uses_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR, " ")

    assert server_threadpool_max_workers(_POSTGRES) == 252


@pytest.mark.parametrize("raw", ["0", "-4", "many", "1.5"])
def test_invalid_override_fails_loud(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR, raw)

    with pytest.raises(RuntimeError, match=SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR):
        server_threadpool_max_workers(_POSTGRES)


def test_installed_executor_runs_to_thread_beyond_32_at_once() -> None:
    workers = 40
    started = threading.Barrier(workers, timeout=10)

    async def scenario() -> list[str]:
        install_server_default_executor(workers)

        def wait_for_all() -> str:
            # Passes only if every call holds its own thread at the same time.
            started.wait()
            return threading.current_thread().name

        return await asyncio.gather(*(asyncio.to_thread(wait_for_all) for _ in range(workers)))

    names = asyncio.run(scenario())

    assert len(set(names)) == workers
    assert all(name.startswith("asyncio_") for name in names)


async def _dummy_app(scope: object, receive: object, send: object) -> None:
    """Minimal ASGI callable so uvicorn.Config has something to hold."""


@pytest.mark.parametrize(("workers", "expected"), [(None, ["serve"]), (7, ["install 7", "serve"])])
def test_server_sizes_the_executor_before_serving(
    monkeypatch: pytest.MonkeyPatch, workers: int | None, expected: list[str]
) -> None:
    calls: list[str] = []
    seen: dict[str, object] = {}

    async def _base_serve(self: uvicorn.server.Server, sockets: object = None) -> None:
        # The app's startup runs inside the base serve, after the executor is in place.
        calls.append("serve")
        seen["sockets"] = sockets

    monkeypatch.setattr(uvicorn.server.Server, "serve", _base_serve)
    monkeypatch.setattr(
        default_executor,
        "install_server_default_executor",
        lambda max_workers: calls.append(f"install {max_workers}"),
    )
    sentinel = object()
    server = ShutdownSignalingServer(uvicorn.Config(_dummy_app), default_executor_workers=workers)

    asyncio.run(server.serve(sockets=sentinel))  # type: ignore[arg-type]

    assert calls == expected
    assert seen["sockets"] is sentinel
