"""The independent health probe retains timings and errors through caller cleanup."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import FrameType, SimpleNamespace

import pytest

from tests._helpers.loop_responsiveness import (
    SERVER_LOOP_TIMINGS_BOOTSTRAP,
    ProbeSample,
    ProbeWindow,
    assert_responsive,
    format_stall_diagnostics,
    out_of_process_probe,
)


@pytest.mark.parametrize(
    ("status", "cleanup_failure"),
    [(200, None), (503, None), (200, "timeout"), (200, "missing")],
)
def test_out_of_process_probe_records_samples_when_caller_raises(
    tmp_path: Path, status: int, cleanup_failure: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"health")

        def log_message(self, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started = time.monotonic()
        output = tmp_path / "probe.jsonl"
        try:
            expected_error = {
                None: RuntimeError,
                "timeout": subprocess.TimeoutExpired,
                "missing": FileNotFoundError,
            }[cleanup_failure]
            if cleanup_failure == "timeout":
                original_wait = subprocess.Popen.wait

                def wait(process: subprocess.Popen[bytes], timeout: float | None = None) -> int:
                    result = original_wait(process, timeout=timeout)
                    if timeout == 65:
                        raise subprocess.TimeoutExpired(process.args, timeout)
                    return result

                monkeypatch.setattr(subprocess.Popen, "wait", wait)
            with pytest.raises(expected_error):
                with out_of_process_probe(
                    f"http://127.0.0.1:{server.server_port}/health", output
                ) as samples:
                    if cleanup_failure == "missing":
                        output.unlink()
                    raise RuntimeError("caller failed")
            if cleanup_failure:
                return
            ended = time.monotonic()
            assert samples
            assert all(started <= sample.started <= sample.finished <= ended for sample in samples)
            assert {sample.error for sample in samples} == {None if status == 200 else "HTTP 503"}
            assert len(output.read_text().splitlines()) == len(samples)
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_assert_responsive_rejects_empty_window() -> None:
    window = ProbeWindow("out-of-process probe", 1.0, 2.0, ())
    with pytest.raises(AssertionError, match="probe recorded no samples"):
        assert_responsive(window, max_latency_s=0.1, min_samples=5)


@pytest.mark.parametrize("thread_usage_available", [True, False])
def test_server_watchdog_reports_a_blocked_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, thread_usage_available: bool
) -> None:
    import uvicorn

    watchdog_observed = threading.Event()
    blocked_call = "watchdog_observed.wait(0.5)"

    async def main_loop(server: object) -> None:
        loop = asyncio.get_running_loop()
        # An unrelated capture can take a stall's only capture, so block again after fresh ticks.
        for _ in range(10):
            blocked = loop.create_future()
            loop.call_later(
                0.02, lambda future=blocked: future.set_result(watchdog_observed.wait(0.5))
            )
            if await blocked:
                break
        await asyncio.sleep(0.02)

    def capture_stack(frame: FrameType, *, limit: int) -> list[str]:
        stack = traceback.format_stack(frame, limit=limit)
        # A capture of earlier work, such as a slow start, must not release the blocked wait.
        if any(blocked_call in line for line in stack):
            watchdog_observed.set()
        return stack

    monkeypatch.setattr(uvicorn.Server, "main_loop", main_loop)
    timings = tmp_path / "timings.json"
    monkeypatch.setenv("E2E_SERVER_TIMINGS", str(timings))
    namespace = {}
    exec(SERVER_LOOP_TIMINGS_BOOTSTRAP.split("\nuvicorn.Server.main_loop =")[0], namespace)
    namespace["traceback"] = SimpleNamespace(format_stack=capture_stack)
    if not thread_usage_available:
        namespace["resource"] = None
    started, wall = time.monotonic(), time.time()
    asyncio.run(namespace["monitored_loop"](None))
    ended = time.monotonic()
    events = json.loads(timings.read_text())["events"]
    watchdog = [
        name for name, _, _ in events if name.startswith("watchdog") and blocked_call in name
    ]
    assert watchdog
    lag = [name for name, _, _ in events if name.startswith("loop lag")]
    assert any("context-switches voluntary" in name for name in lag) == (
        thread_usage_available and sys.platform == "linux"
    )
    sample = ProbeSample(started, ended - started)
    diagnostics = format_stall_diagnostics(
        ProbeWindow("blocked loop", started, ended, (sample,)),
        [sample],
        started_wall=wall,
        server_events=events,
    )
    assert watchdog[0] in diagnostics
    assert "loop lag thread-cpu" in diagnostics
