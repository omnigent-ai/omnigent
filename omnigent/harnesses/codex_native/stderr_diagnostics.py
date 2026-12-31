"""Best-effort Codex stderr export, isolated from subprocess pipe draining."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path

from omnigent.harnesses.codex_native.bridge import _STATE_FILE, read_bridge_state
from omnigent.harnesses.diagnostics import (
    MAX_STDERR_RECORD_BYTES,
    STDERR_QUEUE_BYTES,
    STDERR_QUEUE_RECORDS,
    HarnessStderrExporter,
    report_stderr_capture_start_failure,
)
from omnigent.process_logging import harness_stderr_capture_enabled

CODEX_DIAGNOSTIC_RUST_LOG = (
    "warn,codex_core::client=info,codex_core::tools::parallel=debug,"
    "codex_core::mcp=info,codex_http_client=debug,codex_client::default_client=debug,"
    "codex_rmcp_client::stdio_server_launcher=info,"
    "codex_code_mode::timing=debug"
)
__all__ = ["MAX_STDERR_RECORD_BYTES", "CodexStderrDiagnostics", "report_capture_start_failure"]
_QUEUE_BYTES = STDERR_QUEUE_BYTES
_QUEUE_RECORDS = STDERR_QUEUE_RECORDS
_HARNESS = "codex-native"
_SOURCE_KIND = "codex_app_server_stderr"
_THREAD_PREFIX = "codex-stderr-diagnostics"
_logger = logging.getLogger(__name__)


def codex_app_server_diagnostic_env(env: Mapping[str, str]) -> dict[str, str]:
    """Enable native runtime stderr diagnostics only for opted-in app-servers.

    Keep explicit launch/host filters, including an empty value or ``off``.
    Broad core/protocol debug filters can include prompts and tool payloads;
    the default selects request metadata, runtime timing, and warnings instead.
    """
    configured = dict(env)
    if harness_stderr_capture_enabled():
        configured.setdefault("RUST_LOG", os.environ.get("RUST_LOG", CODEX_DIAGNOSTIC_RUST_LOG))
    return configured


def report_capture_start_failure(*, session_id: str | None, pid: int, error_type: str) -> None:
    """Best-effort, payload-free warning without logging I/O on the pipe reader."""
    report_stderr_capture_start_failure(
        logger=_logger,
        label="Codex",
        harness=_HARNESS,
        source_kind=_SOURCE_KIND,
        thread_prefix="codex-stderr",
        session_id=session_id,
        pid=pid,
        error_type=error_type,
    )


class CodexStderrDiagnostics(HarnessStderrExporter):
    """Codex app-server stderr export with attribution from bridge state."""

    def __init__(self, *, session_id: str | None, bridge_dir: Path, pid: int) -> None:
        self._fallback_session_id = session_id
        self._bridge_session_id = session_id
        self._state_signature: tuple[int, int, int, int] | None = None
        self._bridge_dir = bridge_dir
        self._state_path = bridge_dir / _STATE_FILE

        super().__init__(
            logger=_logger,
            label="Codex",
            harness=_HARNESS,
            source_kind=_SOURCE_KIND,
            thread_prefix=_THREAD_PREFIX,
            pid=pid,
            session_id=self._resolve_session_id,
        )

    def _resolve_session_id(self) -> str | None:
        """Avoid reparsing bridge state unless its atomically replaced file changed."""
        try:
            stat = self._state_path.stat()
        except OSError:
            return self._fallback_session_id
        signature = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        if signature == self._state_signature:
            return self._bridge_session_id
        state = read_bridge_state(self._bridge_dir)
        if state is None:
            return self._fallback_session_id
        self._state_signature = signature
        self._bridge_session_id = state.session_id
        return self._bridge_session_id
