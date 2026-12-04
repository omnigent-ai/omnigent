"""The access log is written in batches without losing, changing or reordering lines."""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.server import access_log


def _log_access(status: int, path: str) -> None:
    """Log an access line the way uvicorn does."""
    logging.getLogger(access_log.ACCESS_LOGGER_NAME).info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", path, "1.1", status
    )


@pytest.fixture
def server_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The access logger and another logger writing one file, as the server sets them up."""
    # No flusher thread: lines are written only when the test makes them.
    monkeypatch.setattr(access_log, "_start_flusher", lambda: None)
    monkeypatch.setattr(access_log, "_wake", threading.Event())
    path = tmp_path / "server.log"
    names = (access_log.ACCESS_LOGGER_NAME, "omnigent")
    saved = {
        name: (logging.getLogger(name).handlers[:], logging.getLogger(name).propagate)
        for name in names
    }
    saved_filters = {
        id(handler): (handler, handler.filters[:])
        for name in access_log.SHARED_LOGGER_NAMES
        for handler in logging.getLogger(name).handlers
    }
    handlers = []
    for name in names:
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        handlers.append(handler)
    access_log.install_batched_access_log()
    yield path
    for name, (old, propagate) in saved.items():
        for handler in logging.getLogger(name).handlers:
            handler.close()
        logging.getLogger(name).handlers = old
        logging.getLogger(name).propagate = propagate
    for handler, filters in saved_filters.values():
        handler.filters = filters
    for handler in handlers:
        handler.close()


def test_lines_wait_for_a_batch_and_keep_their_order(server_logging: Path) -> None:
    for index in range(3):
        _log_access(200, f"/v1/sessions/{index}")
    assert server_logging.read_text() == ""
    access_log.flush_access_logs()
    assert server_logging.read_text().splitlines() == [
        f'uvicorn.access 127.0.0.1:5000 - "GET /v1/sessions/{index} HTTP/1.1" 200'
        for index in range(3)
    ]


def test_a_5xx_line_or_another_record_writes_pending_lines_first(server_logging: Path) -> None:
    _log_access(200, "/a")
    _log_access(502, "/b")
    assert server_logging.read_text().splitlines() == [
        'uvicorn.access 127.0.0.1:5000 - "GET /a HTTP/1.1" 200',
        'uvicorn.access 127.0.0.1:5000 - "GET /b HTTP/1.1" 502',
    ]
    _log_access(200, "/c")
    logging.getLogger("omnigent.server.slow_requests").warning("Slow request: GET /c")
    assert server_logging.read_text().splitlines()[2:] == [
        'uvicorn.access 127.0.0.1:5000 - "GET /c HTTP/1.1" 200',
        "omnigent.server.slow_requests Slow request: GET /c",
    ]


def test_closing_writes_what_is_left(server_logging: Path) -> None:
    access = logging.getLogger(access_log.ACCESS_LOGGER_NAME)
    _log_access(200, "/last")
    (batched,) = access.handlers
    assert isinstance(batched, access_log.BatchedAccessLogHandler)
    batched.close()
    assert (
        server_logging.read_text() == 'uvicorn.access 127.0.0.1:5000 - "GET /last HTTP/1.1" 200\n'
    )


def test_a_handler_without_a_file_keeps_writing_each_line(server_logging: Path) -> None:
    access = logging.getLogger(access_log.ACCESS_LOGGER_NAME)
    captured = io.StringIO()
    in_memory = logging.StreamHandler(captured)
    access.addHandler(in_memory)
    access_log.install_batched_access_log()
    assert in_memory in access.handlers
    _log_access(200, "/now")
    assert captured.getvalue() == '127.0.0.1:5000 - "GET /now HTTP/1.1" 200\n'


def test_handlers_keep_their_configured_order(server_logging: Path, tmp_path: Path) -> None:
    access = logging.getLogger(access_log.ACCESS_LOGGER_NAME)
    (first,) = access.handlers
    in_memory = logging.StreamHandler(io.StringIO())
    last = logging.FileHandler(tmp_path / "mirror.log", encoding="utf-8")
    access.handlers = [first, in_memory, last]
    access_log.install_batched_access_log()
    wrapped_first, kept, wrapped_last = access.handlers
    assert wrapped_first is first
    assert kept is in_memory
    assert isinstance(wrapped_last, access_log.BatchedAccessLogHandler)
    assert wrapped_last.target is last


def test_uvicorns_default_stdout_log_is_complete_when_the_process_exits() -> None:
    """The Databricks app keeps uvicorn's default config, where the access log is stdout."""
    script = textwrap.dedent(
        """
        import logging, logging.config
        import uvicorn.config
        from omnigent.server import access_log

        logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)
        access_log.install_batched_access_log()
        handlers = logging.getLogger("uvicorn.access").handlers
        assert all(isinstance(h, access_log.BatchedAccessLogHandler) for h in handlers), handlers
        access = logging.getLogger("uvicorn.access")
        for index in range(300):
            path = f"/v1/sessions/{index}"
            access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", path, "1.1", 200)
        """
    )
    repo = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([repo, os.environ.get("PYTHONPATH", "")])}
    finished = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )
    assert finished.returncode == 0, finished.stderr
    paths = [line.split('"')[1].split()[1] for line in finished.stdout.splitlines()]
    assert paths == [f"/v1/sessions/{index}" for index in range(300)]
