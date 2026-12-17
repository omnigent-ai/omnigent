"""Sizing and installing the server's asyncio default executor."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import uvicorn
import uvicorn.server

from omnigent.server import default_executor, feature_flags
from omnigent.server.default_executor import (
    SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR,
    ServerDefaultExecutor,
    install_server_default_executor,
    server_threadpool_max_workers,
)
from omnigent.server.feature_flags import (
    FEATURES_ENV_VAR,
    Feature,
    FeatureFlags,
    resolve_feature_flags,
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


def _flags(*names: str) -> FeatureFlags:
    return resolve_feature_flags({FEATURES_ENV_VAR: ",".join(names)})


@pytest.fixture
def serving_flags(monkeypatch: pytest.MonkeyPatch) -> list[FeatureFlags]:
    """The flags this process serves with, read live by the installed executor."""
    current = [_flags()]
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda: current[0])
    return current


def test_sized_pool_runs_beyond_32_calls_at_once_while_the_flag_is_on(
    serving_flags: list[FeatureFlags],
) -> None:
    serving_flags[0] = _flags("database_sized_executor")
    together = threading.Barrier(40, timeout=10)

    def wait_for_all() -> str:
        # Returns only if every call holds its own thread at the same time.
        together.wait()
        return threading.current_thread().name

    async def scenario() -> list[str]:
        install_server_default_executor(40)
        return await asyncio.gather(*(asyncio.to_thread(wait_for_all) for _ in range(40)))

    names = asyncio.run(scenario())

    assert len(set(names)) == 40
    assert all(name.startswith("asyncio_sized_") for name in names)


def test_flag_off_keeps_pythons_default_executor() -> None:
    executor = ServerDefaultExecutor(40, lambda: False)
    try:
        names = {
            executor.submit(threading.current_thread).result(timeout=5).name for _ in range(3)
        }
        # Python's own size for the lazily created default.
        assert executor._max_workers == min(32, (os.cpu_count() or 1) + 4)
        assert all(name.startswith("asyncio_") and "sized" not in name for name in names)
        assert executor._sized._threads == set()
    finally:
        executor.shutdown()


def test_flag_is_read_on_every_job_so_it_turns_off_live() -> None:
    enabled = [True]
    executor = ServerDefaultExecutor(40, lambda: enabled[0])
    try:
        on = executor.submit(threading.current_thread).result(timeout=5).name
        enabled[0] = False
        off = executor.submit(threading.current_thread).result(timeout=5).name
    finally:
        executor.shutdown()

    assert on.startswith("asyncio_sized_")
    assert off.startswith("asyncio_") and "sized" not in off


def test_shutdown_stops_both_pools() -> None:
    executor = ServerDefaultExecutor(4, lambda: True)
    executor.submit(lambda: None).result(timeout=5)
    executor.shutdown()

    with pytest.raises(RuntimeError):
        executor._sized.submit(lambda: None)
    with pytest.raises(RuntimeError):
        ThreadPoolExecutor.submit(executor, lambda: None)


@pytest.mark.parametrize(
    ("override", "enabled"),
    [
        ("", False),
        ("serving_capacity", True),
        ("serving_capacity,-database_sized_executor", False),
        ("database_sized_executor", True),
    ],
)
def test_database_sized_executor_follows_serving_capacity_unless_named(
    override: str, enabled: bool
) -> None:
    flags = resolve_feature_flags({FEATURES_ENV_VAR: override})

    assert flags.enabled(Feature.DATABASE_SIZED_EXECUTOR) is enabled
    assert "database_sized_executor" not in flags.frontend_dict()


def test_flag_reader_is_off_outside_a_server_and_on_a_failing_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", None)
    assert feature_flags.database_sized_executor_enabled() is False

    def failing() -> FeatureFlags:
        raise RuntimeError("provider down")

    monkeypatch.setattr(feature_flags, "_serving_feature_flags", failing)
    assert feature_flags.database_sized_executor_enabled() is False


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
