"""The independent health probe retains timings and errors through caller cleanup."""

from __future__ import annotations

import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests._helpers.loop_responsiveness import ProbeWindow, assert_responsive, out_of_process_probe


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
