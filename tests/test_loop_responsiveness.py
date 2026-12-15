"""The independent health probe retains timings and errors through caller cleanup."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests._helpers.loop_responsiveness import out_of_process_probe


@pytest.mark.parametrize("status", [200, 503])
def test_out_of_process_probe_records_samples_when_caller_raises(
    tmp_path: Path, status: int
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
            with pytest.raises(RuntimeError, match="caller failed"):
                with out_of_process_probe(
                    f"http://127.0.0.1:{server.server_port}/health", output
                ) as samples:
                    raise RuntimeError("caller failed")
            ended = time.monotonic()
            assert samples
            assert all(started <= sample.started <= sample.finished <= ended for sample in samples)
            assert {sample.error for sample in samples} == {None if status == 200 else "HTTP 503"}
            assert len(output.read_text().splitlines()) == len(samples)
        finally:
            server.shutdown()
            thread.join(timeout=5)
