"""Write the access log in short batches instead of flushing every line.

The access log gets one line per request, so flushing each line costs a write
per request even when the poll cache answers it. Batched handlers format each
line when it's logged, in the request's own context, and write the pending
lines at most ``FLUSH_INTERVAL_S`` later. A warning or a 5xx line is written at
once; any other log record first writes the pending access lines, so lines keep
their order; and a clean shutdown writes whatever is left.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import weakref

ACCESS_LOGGER_NAME = "uvicorn.access"
# Other loggers whose records share a destination with the access log.
SHARED_LOGGER_NAMES = ("", "omnigent", "uvicorn", "uvicorn.error")
FLUSH_INTERVAL_S = 0.25
MAX_PENDING_LINES = 256
_STATUS_ARG = 4  # uvicorn logs (client, method, path, http version, status)

_handlers: weakref.WeakSet[BatchedAccessLogHandler] = weakref.WeakSet()
_registry_lock = threading.Lock()
_wake = threading.Event()
_flusher_started = False


def _urgent(record: logging.LogRecord) -> bool:
    if record.levelno >= logging.WARNING:
        return True
    args = record.args
    status = args[_STATUS_ARG] if isinstance(args, tuple) and len(args) > _STATUS_ARG else None
    return isinstance(status, int) and status >= 500


class BatchedAccessLogHandler(logging.Handler):
    """Writes *target*'s lines in batches, through *target*'s own stream and format."""

    def __init__(self, target: logging.StreamHandler) -> None:  # type: ignore[type-arg]
        super().__init__(level=target.level)
        self.target = target
        self._pending: list[str] = []
        with _registry_lock:
            _handlers.add(self)

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < self.target.level or not self.target.filter(record):
            return
        try:
            line = self.target.format(record) + self.target.terminator
        except Exception:  # noqa: BLE001 — a log handler reports its own failures, never raises
            self.handleError(record)
            return
        self._pending.append(line)
        if _urgent(record) or len(self._pending) >= MAX_PENDING_LINES:
            self.flush()
        else:
            _start_flusher()
            _wake.set()

    def flush(self) -> None:
        # Held through the write so batches from different threads stay in order.
        self.acquire()
        try:
            if not self._pending:
                return
            text = "".join(self._pending)
            self._pending = []
            self.target.acquire()
            try:
                self.target.stream.write(text)
                self.target.flush()
            except Exception:  # noqa: BLE001 — a log handler reports its own failures, never raises
                self.handleError(logging.makeLogRecord({"msg": "access log write failed"}))
            finally:
                self.target.release()
        finally:
            self.release()

    def close(self) -> None:
        self.flush()
        with _registry_lock:
            _handlers.discard(self)
        self.target.close()
        super().close()


def flush_access_logs() -> None:
    """Write every batched handler's pending access lines now."""
    with _registry_lock:
        handlers = list(_handlers)
    for handler in handlers:
        handler.flush()


class FlushAccessLogFirst(logging.Filter):
    """Writes pending access lines before another record, so the log keeps its order."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: ARG002 — any record does
        flush_access_logs()
        return True


def _flush_loop() -> None:
    while True:
        _wake.wait()
        time.sleep(FLUSH_INTERVAL_S)
        _wake.clear()
        flush_access_logs()


def _start_flusher() -> None:
    global _flusher_started
    if _flusher_started:
        return
    with _registry_lock:
        if _flusher_started:
            return
        threading.Thread(target=_flush_loop, name="access-log-flusher", daemon=True).start()
        _flusher_started = True


def _flusher_gone_after_fork() -> None:
    global _flusher_started
    _flusher_started = False


os.register_at_fork(after_in_child=_flusher_gone_after_fork)


def _writes_to_a_file(handler: logging.Handler) -> bool:
    stream = getattr(handler, "stream", None)
    try:
        return stream is not None and isinstance(stream.fileno(), int)
    except (AttributeError, OSError, ValueError):
        return False


def install_batched_access_log() -> None:
    """Batch the access log's file and terminal handlers, as logging is configured now.

    Runs after the server configured logging. Handlers that don't write to a file
    descriptor, such as in-memory capture, keep writing each line at once.
    """
    access_logger = logging.getLogger(ACCESS_LOGGER_NAME)
    handlers = [
        BatchedAccessLogHandler(handler)
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, BatchedAccessLogHandler)
        and _writes_to_a_file(handler)
        else handler
        for handler in access_logger.handlers
    ]
    if handlers == access_logger.handlers:
        return
    # In place, so the handlers run in their configured order: the access formatter
    # adds a request's duration and IDs to the first line it formats.
    access_logger.handlers = handlers
    for name in SHARED_LOGGER_NAMES:
        for handler in logging.getLogger(name).handlers:
            if not any(isinstance(item, FlushAccessLogFirst) for item in handler.filters):
                handler.addFilter(FlushAccessLogFirst())
