"""Throwaway CI experiment instrumentation for the E2E UI suite. Not meant for main.

For every test this records its wall-clock window, the time it spent in sleeps,
fixed Playwright waits and page navigations, the setup time of each fixture it
set up, and the stack readiness waits that ``tests/_helpers/server_runner.py``
reports through :func:`note`.

With ``--exp-recording-parity`` set to 0 or 1, trace, video and screenshot capture
is switched off for half of the tests, chosen by a stable hash of the node ID.
Two runs with opposite parities give every test one run with capture and one
without, on the same shard, so the cost of capture can be measured while the
runner-to-runner speed difference cancels out.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import time
import zlib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

_current: dict[str, Any] | None = None
_out_path: Path | None = None
_real_sleep = time.sleep
_real_async_sleep = asyncio.sleep
_CAPTURE_OPTIONS = ("tracing", "video", "screenshot")


def note(key: str, seconds: float, **counts: int) -> None:
    """Add ``seconds`` (and any counts) under ``key`` for the test that is running."""
    if _current is None:
        return
    bucket = _current["notes"].setdefault(key, {"n": 0, "s": 0.0})
    bucket["n"] += 1
    bucket["s"] += seconds
    for name, value in counts.items():
        bucket[name] = bucket.get(name, 0) + value


def current_value(field: str) -> float:
    """Return the running test's accumulated value for ``field``, or 0 outside a test."""
    if _current is None:
        return 0.0
    return float(_current.get(field, 0.0))


def _add(field: str, seconds: float) -> None:
    if _current is not None:
        _current[field] = _current.get(field, 0.0) + seconds


def _timed_sleep(seconds: float) -> None:
    start = time.perf_counter()
    try:
        _real_sleep(seconds)
    finally:
        _add("sleep_s", time.perf_counter() - start)


async def _timed_async_sleep(delay: float, result: Any = None) -> Any:
    start = time.perf_counter()
    try:
        return await _real_async_sleep(delay, result)
    finally:
        _add("async_sleep_s", time.perf_counter() - start)


def _wrap_sync(cls: Any, name: str, field: str) -> None:
    original = getattr(cls, name)

    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        try:
            return original(self, *args, **kwargs)
        finally:
            _add(field, time.perf_counter() - start)
            _add(field.replace("_s", "_n"), 1.0)

    setattr(cls, name, wrapped)


def _wrap_async(cls: Any, name: str, field: str) -> None:
    original = getattr(cls, name)

    async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        start = time.perf_counter()
        try:
            return await original(self, *args, **kwargs)
        finally:
            _add(field, time.perf_counter() - start)
            _add(field.replace("_s", "_n"), 1.0)

    setattr(cls, name, wrapped)


def _patch_playwright() -> None:
    from playwright.async_api import Frame as AsyncFrame
    from playwright.async_api import Page as AsyncPage
    from playwright.sync_api import Frame, Page

    for cls in (Page, Frame):
        _wrap_sync(cls, "wait_for_timeout", "pw_wait_s")
    for cls in (AsyncPage, AsyncFrame):
        _wrap_async(cls, "wait_for_timeout", "pw_wait_s")
    for name in ("goto", "reload"):
        _wrap_sync(Page, name, "goto_s")
        _wrap_async(AsyncPage, name, "goto_s")


def _cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor()


def _write(record: dict[str, Any]) -> None:
    if _out_path is None:
        return
    with _out_path.open("a") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--exp-out", type=Path, default=None, help="Experiment output directory.")
    parser.addoption(
        "--exp-recording-parity",
        type=int,
        default=-1,
        help="Turn capture off for tests whose node-ID hash has this parity (-1: never).",
    )


def pytest_configure(config: pytest.Config) -> None:
    global _out_path
    out = config.getoption("--exp-out")
    workerinput = getattr(config, "workerinput", None)
    if out is None or (workerinput is None and config.getoption("numprocesses", default=0)):
        return
    worker = workerinput["workerid"] if workerinput is not None else "main"
    out.mkdir(parents=True, exist_ok=True)
    _out_path = out / f"exp-{worker}.jsonl"
    _out_path.write_text("")
    setattr(time, "sleep", _timed_sleep)  # noqa: B010
    setattr(asyncio, "sleep", _timed_async_sleep)  # noqa: B010
    _patch_playwright()
    _write(
        {
            "type": "header",
            "worker": worker,
            "cpu_model": _cpu_model(),
            "nproc": os.cpu_count(),
            "parity": config.getoption("--exp-recording-parity"),
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "shard": os.environ.get("SHARD_ID"),
        }
    )


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef: Any, request: Any) -> Generator[None, Any, Any]:
    start = time.perf_counter()
    try:
        return (yield)
    finally:
        if _current is not None:
            key = f"{fixturedef.argname}@{fixturedef.scope}"
            fixtures = _current["fixtures"]
            fixtures[key] = fixtures.get(key, 0.0) + time.perf_counter() - start


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: Any) -> Generator[None, Any, Any]:
    global _current
    if _out_path is None:
        return (yield)
    config = item.config
    parity = config.getoption("--exp-recording-parity")
    capture_off = parity >= 0 and zlib.crc32(item.nodeid.encode()) % 2 == parity
    saved: dict[str, Any] = {}
    if capture_off:
        for name in _CAPTURE_OPTIONS:
            if hasattr(config.option, name):
                saved[name] = getattr(config.option, name)
                setattr(config.option, name, "off")
        setattr(item, "_exp_capture_off", True)  # noqa: B010
    _current = {"type": "test", "nodeid": item.nodeid, "fixtures": {}, "notes": {}}
    wall_start = time.time()
    perf_start = time.perf_counter()
    cpu_start = os.times()
    try:
        return (yield)
    finally:
        record = _current
        _current = None
        for name, value in saved.items():
            setattr(config.option, name, value)
        cpu_end = os.times()
        record.update(
            capture="off" if capture_off else "on",
            wall_start=wall_start,
            duration=time.perf_counter() - perf_start,
            worker_cpu_s=(cpu_end.user - cpu_start.user) + (cpu_end.system - cpu_start.system),
        )
        _write(record)
