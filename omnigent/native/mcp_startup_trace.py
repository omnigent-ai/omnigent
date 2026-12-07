"""Payload-free startup phases for the opted-in Codex MCP bridge."""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from omnigent.process_logging import (
    create_process_log_path,
    harness_stderr_capture_enabled,
    logs_root,
)

Phase = Literal[
    "process_start",
    "imports_done",
    "configuration_read",
    "initialize_received",
    "initialize_answered",
    "tools_list_received",
    "tools_list_handler_returned",
    "tools_list_served",
    "relay_connection_attempt",
    "relay_connection_succeeded",
    "relay_connection_failed",
    "process_failed",
    "process_exit",
]


class McpStartupTrace:
    """Write each fixed phase once, without accepting request or error text."""

    def __init__(self) -> None:
        self._enabled = False
        self._path: Path | None = None
        self._seen: set[Phase] = set()
        self._lock = threading.Lock()

    def start(self) -> None:
        """Enable tracing before importing the shared bridge."""
        self._enabled = harness_stderr_capture_enabled()
        if self._enabled:
            with contextlib.suppress(OSError, RuntimeError):
                (logs_root() / "mcp-bridge").mkdir(mode=0o700, parents=True, exist_ok=True)
                self._path = create_process_log_path("mcp-bridge", prefix=f"bridge-{os.getpid()}-")
            self.record("process_start")

    def record(self, phase: Phase) -> bool:
        """Return whether this was the first observation of an enabled phase."""
        if not self._enabled:
            return False
        with self._lock:
            if phase in self._seen:
                return False
            self._seen.add(phase)
            line = (
                f"{datetime.now(UTC).isoformat()} mcp_bridge_startup "
                f"pid={os.getpid()} phase={phase}\n"
            )
            with contextlib.suppress(OSError, ValueError):
                if self._path is not None:
                    self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    descriptor = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
                        stream.write(line)
            with contextlib.suppress(OSError, ValueError):
                sys.stderr.write(line)
                sys.stderr.flush()
            return True


trace = McpStartupTrace()
