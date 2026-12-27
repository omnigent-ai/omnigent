"""E2E: a log disk that stops taking writes doesn't freeze ``omnigent server``.

The server logs on its event loop: uvicorn's access line for every request, and
the server's own records. If those records are written and flushed to the log
file on the loop, every request waits for the disk. On a slow or saturated disk
(a network volume, a burst-exhausted cloud disk, an ext4 journal commit that
holds the log inode) one write can take hundreds of milliseconds, and the whole
server stalls for that long.

The server here is real and starts the way users start it (``python -m
omnigent server``). Its process log (``OMNIGENT_PROCESS_LOG_FILE``) is a FIFO
the test reads, with the pipe shrunk to one page. While the test reads, writes
are as fast as on any disk. Then the test stops reading for a few seconds, the
way a stalled disk stops completing writes, and drives requests while it probes
``GET /health``. Every probe call during the pause must answer quickly. When
the test reads again, every request it drove must reach the log, in order:
records are delayed, never dropped.

A FIFO models "the write doesn't return until the device takes it" without
root or a device-mapper delay target, so it runs in CI. The stall it produces
lasts as long as the pause rather than one device I/O, but the code path is
the same: ``FileHandler.emit`` writing and flushing on the loop thread.

Run: uv run --no-sync pytest tests/e2e/test_server_log_writes_off_event_loop_e2e.py -v -s
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.polling import poll_until

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="shrinks the FIFO's pipe with Linux F_SETPIPE_SZ"
)

# ``python -m omnigent``: the real entry point, including its logging setup.
_PYTHON_M_OMNIGENT = (
    'import runpy\n\nrunpy.run_module("omnigent", run_name="__main__", alter_sys=True)\n'
)
_PAUSE_S = 4.0
# A healthy /health answers in milliseconds; a server blocked on its log
# answers only when the test reads again, up to the whole pause later.
_MAX_PROBE_LATENCY_S = 1.0
_MIN_PROBE_CALLS = 5
_DRIVE_LINE = re.compile(r'"GET /health\?drive=(\d+) HTTP/1\.1" 200')


class _LogReader:
    """Reads a FIFO into memory on a thread while ``flowing`` is set."""

    def __init__(self, fifo: Path) -> None:
        # Opening the read end non-blocking succeeds with no writer yet.
        self._fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        # One page: a few dozen log lines fill it once reading stops.
        fcntl.fcntl(self._fd, fcntl.F_SETPIPE_SZ, os.sysconf("SC_PAGE_SIZE"))
        self.flowing = threading.Event()
        self.flowing.set()
        self._stop = threading.Event()
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="log-reader", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self.flowing.wait(0.05):
                continue
            ready, _, _ = select.select([self._fd], [], [], 0.05)
            if not ready:
                continue
            try:
                chunk = os.read(self._fd, 1 << 16)
            except BlockingIOError:
                continue
            if not chunk:
                # No writer has the FIFO open (yet, or any more).
                time.sleep(0.05)
                continue
            with self._lock:
                self._chunks.append(chunk)

    def text(self) -> str:
        with self._lock:
            return b"".join(self._chunks).decode("utf-8", errors="replace")

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        os.close(self._fd)


@contextmanager
def _fifo_log_reader(fifo: Path) -> Iterator[_LogReader]:
    os.mkfifo(fifo)
    reader = _LogReader(fifo)
    try:
        yield reader
    finally:
        reader.close()


def test_stalled_log_writes_do_not_stall_the_server(tmp_path: Path) -> None:
    fifo = tmp_path / "server-log.fifo"
    with _fifo_log_reader(fifo) as reader:
        driven: list[int] = []
        with (
            isolated_local_server(
                tmp_path / "server",
                bootstrap=_PYTHON_M_OMNIGENT,
                env={"OMNIGENT_PROCESS_LOG_FILE": str(fifo)},
            ) as base_url,
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as probe,
            httpx.Client(base_url=base_url, trust_env=False, timeout=60.0) as client,
        ):
            probe.wait_for_samples(5)
            poll_until(lambda: '"GET /health HTTP/1.1" 200' in reader.text(), timeout_s=30)

            # A user's requests keep coming while the log is stalled. They run on
            # their own thread: on a server blocked on its log they hang until
            # the test reads again.
            stop_driving = threading.Event()
            drive_errors: list[BaseException] = []

            def drive() -> None:
                try:
                    while not stop_driving.is_set():
                        n = len(driven)
                        client.get("/health", params={"drive": n}).raise_for_status()
                        driven.append(n)
                except BaseException as exc:
                    drive_errors.append(exc)

            driver = threading.Thread(target=drive, name="drive", daemon=True)
            reader.flowing.clear()
            started = ResponsivenessProbe.mark()
            driver.start()
            try:
                time.sleep(_PAUSE_S)
            finally:
                ended = ResponsivenessProbe.mark()
                reader.flowing.set()
                stop_driving.set()
                driver.join(timeout=60)
            assert not drive_errors, drive_errors
            window = probe.window(started, ended, label="GET /health while the log is stalled")

            # Records were delayed, not dropped: every driven request reaches the
            # log, in the order it was served.
            def logged() -> list[int]:
                return [int(m) for m in _DRIVE_LINE.findall(reader.text())]

            poll_until(lambda: len(logged()) >= len(driven), timeout_s=30)
            assert logged() == driven

        print(
            json.dumps({**window.as_dict(), "driven_requests": len(driven), "pause_s": _PAUSE_S})
        )
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
