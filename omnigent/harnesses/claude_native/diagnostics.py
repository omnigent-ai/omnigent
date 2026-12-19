"""Opt-in, bounded forwarding of Claude's native diagnostic file."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from omnigent.debug_logging import debug_event
from omnigent.harnesses.diagnostics import (
    DIAGNOSTIC_TAIL_BYTES,
    bounded_diagnostic_tail,
    sanitize_diagnostic_text,
)
from omnigent.native.failure_telemetry import FailureContext, normalize_failure_context
from omnigent.process_logging import harness_stderr_capture_enabled

CLAUDE_DEBUG_LOG_MARKER = "claude-debug-active.json"
_READ_BYTES = 64 * 1024
_MAX_RECORD_BYTES = 1024 * 1024
_CLOSE_READS = 4
_MARKER_BYTES = 4096
_LAUNCH_ID = re.compile(r"[0-9a-f]{32}\Z")
# Claude Code logs each failed request attempt in full, while its pane row is cut
# to the terminal width, e.g. ``... [ERROR] API error (attempt 3/11): 403 403 Budget ...``.
_API_ERROR_RECORD = re.compile(
    r"^(?P<logged_at>\S+) \[ERROR\] API error \(attempt (?P<attempt>\d+)/\d+\): "
    r"(?P<status>[1-5]\d\d) (?P<error>\S.*)$"
)
_MAX_API_ERROR_CHARS = 2000
# A row shows the attempt Claude just logged; an older record is another turn's.
# Claude stamps records on this host, so only a small lead over this clock is
# accepted (rounding or a clock step); a record further ahead is not this turn's.
_API_ERROR_MAX_AGE_S = 60.0
_API_ERROR_MAX_CLOCK_SKEW_S = 2.0
_PANE_CUT_MARKER = "…"
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Capture:
    filename: str
    launch_id: str


def _is_recent(logged_at: float) -> bool:
    age = time.time() - logged_at
    return -_API_ERROR_MAX_CLOCK_SKEW_S <= age <= _API_ERROR_MAX_AGE_S


@dataclass(frozen=True)
class _ApiErrorRecord:
    launch_id: str
    attempt: int
    status: int
    error: str
    logged_at: float


def _open_directory(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise OSError("Diagnostic directory is not owner-only")
    return fd


def _open_file(directory_fd: int, filename: str) -> int:
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        os.close(fd)
        raise OSError("Diagnostic input is not an owned regular file")
    return fd


def _read_capture(directory_fd: int) -> _Capture | None:
    try:
        fd = _open_file(directory_fd, CLAUDE_DEBUG_LOG_MARKER)
    except FileNotFoundError:
        return None
    try:
        raw = os.read(fd, _MARKER_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _MARKER_BYTES:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        return None
    launch_id = payload.get("launch_id")
    if not isinstance(launch_id, str) or _LAUNCH_ID.fullmatch(launch_id) is None:
        return None
    filename = f"claude-debug-{launch_id}.log"
    return _Capture(filename, launch_id) if payload.get("filename") == filename else None


def _clear_capture(directory_fd: int) -> None:
    with contextlib.suppress(OSError, ValueError):
        capture = _read_capture(directory_fd)
        if capture is not None:
            for filename in (capture.filename, capture.filename + ".1"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(filename, dir_fd=directory_fd)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(CLAUDE_DEBUG_LOG_MARKER, dir_fd=directory_fd)


def augment_claude_debug_args(args: list[str], bridge_dir: Path) -> list[str]:
    """Add a fresh owned debug file when opted in, preserving explicit user flags."""
    if not harness_stderr_capture_enabled():
        return args
    directory_fd: int | None = None
    created: Path | None = None
    try:
        from omnigent.harnesses.claude_native.bridge import _ensure_secure_dir, _write_json_file

        _ensure_secure_dir(bridge_dir)
        directory_fd = _open_directory(bridge_dir)
        _clear_capture(directory_fd)
        separator = args.index("--") if "--" in args else len(args)
        if any(
            arg == "--debug-file" or arg.startswith("--debug-file=") for arg in args[:separator]
        ):
            return args
        launch_id = uuid.uuid4().hex
        filename = f"claude-debug-{launch_id}.log"
        fd = os.open(
            filename,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        os.close(fd)
        created = bridge_dir / filename
        _write_json_file(
            bridge_dir / CLAUDE_DEBUG_LOG_MARKER,
            {"filename": filename, "launch_id": launch_id},
        )
        return [*args[:separator], "--debug-file", str(created), *args[separator:]]
    except Exception:  # noqa: BLE001 — diagnostics must never prevent a launch
        if created is not None:
            with contextlib.suppress(OSError):
                created.unlink()
        return args
    finally:
        if directory_fd is not None:
            os.close(directory_fd)


class ClaudeDebugLogFollower:
    """Follow only the current owned file, with bounded reads and record buffering."""

    def __init__(self, bridge_dir: Path) -> None:
        self._bridge_dir = bridge_dir
        self._capture: _Capture | None = None
        self._fd: int | None = None
        self._offset = 0
        self._pending = bytearray()
        self._dropping = False
        self._closed = False
        self._marker_present: bool | None = None
        self._file_present: bool | None = None
        self._last_read_at: float | None = None
        self._last_read_offset: int | None = None
        self._lines_omitted = 0
        self._bytes_omitted = 0
        self._truncated = False
        self._latest_api_error: _ApiErrorRecord | None = None
        self._health: FailureContext = {
            "diagnostic_capture_enabled": True,
            "diagnostic_capture_state": "not_polled",
        }

    def health_snapshot(self) -> FailureContext:
        """Return the last completed poll's metadata without reading files or taking its lock."""
        if not harness_stderr_capture_enabled():
            return {"diagnostic_capture_enabled": False, "diagnostic_capture_state": "disabled"}
        return dict(self._health)

    def _update_health(self, error: Exception | None = None) -> None:
        state = (
            "read_error"
            if error is not None
            else "missing_marker"
            if not self._marker_present
            else "invalid_marker"
            if self._capture is None
            else "missing_file"
            if not self._file_present
            else "ready"
        )
        self._health = normalize_failure_context(
            {
                "diagnostic_capture_enabled": True,
                "diagnostic_capture_state": state,
                "diagnostic_marker_present": self._marker_present,
                "diagnostic_file_present": self._file_present,
                "diagnostic_last_read_at": self._last_read_at,
                "diagnostic_read_offset": self._last_read_offset,
                "diagnostic_read_error_kind": type(error).__name__ if error is not None else None,
                "diagnostic_lines_omitted": self._lines_omitted,
                "diagnostic_bytes_omitted": self._bytes_omitted,
                "diagnostic_truncated": self._truncated,
                "diagnostic_launch_id": self._capture.launch_id if self._capture else None,
            }
        )

    def _reset_file(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
        self._fd = None
        self._offset = 0
        self._pending.clear()
        self._dropping = False

    def _read(self) -> tuple[bytes, list[str], int]:
        """Read one chunk, draining a renamed inode before switching to its replacement."""
        directory_fd = _open_directory(self._bridge_dir)
        candidate: int | None = None
        omitted_bytes = 0
        try:
            try:
                os.stat(CLAUDE_DEBUG_LOG_MARKER, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                self._marker_present = False
            else:
                self._marker_present = True
            capture = _read_capture(directory_fd)
            if capture != self._capture:
                self._reset_file()
                self._capture = capture
                self._last_read_at = None
                self._last_read_offset = None
                self._lines_omitted = self._bytes_omitted = 0
                self._truncated = False
                self._latest_api_error = None
                # Count the known predecessor only on attachment to this launch;
                # later rotations are handled through the already-open inode.
                if capture is not None:
                    with contextlib.suppress(OSError):
                        predecessor = _open_file(directory_fd, capture.filename + ".1")
                        try:
                            omitted_bytes = os.fstat(predecessor).st_size
                        finally:
                            os.close(predecessor)
            if capture is None:
                return b"", [], omitted_bytes
            with contextlib.suppress(FileNotFoundError):
                candidate = _open_file(directory_fd, capture.filename)
            self._file_present = candidate is not None
            if self._fd is None:
                self._fd, candidate = candidate, None
            if self._fd is None:
                return b"", [], omitted_bytes
            info = os.fstat(self._fd)
            if info.st_size < self._offset:
                os.lseek(self._fd, 0, os.SEEK_SET)
                self._offset = 0
                self._pending.clear()
                self._dropping = False
            raw = os.read(self._fd, _READ_BYTES)
            self._offset += len(raw)
            records: list[str] = []
            if not raw and candidate is not None:
                replacement = os.fstat(candidate)
                if (replacement.st_dev, replacement.st_ino) != (info.st_dev, info.st_ino):
                    records = self._finish_record()
                    self._reset_file()
                    self._fd, candidate = candidate, None
                    raw = os.read(self._fd, _READ_BYTES)
                    self._offset = len(raw)
            self._last_read_at = time.time()
            self._last_read_offset = self._offset
            return raw, records, omitted_bytes
        finally:
            if candidate is not None:
                os.close(candidate)
            os.close(directory_fd)

    def _feed(self, raw: bytes) -> tuple[list[str], int, int]:
        records: list[str] = []
        omitted_lines = omitted_bytes = 0
        pieces = raw.split(b"\n")
        for index, piece in enumerate(pieces):
            newline = index < len(pieces) - 1
            if self._dropping:
                omitted_bytes += len(piece) + newline
                if newline:
                    self._dropping = False
            elif len(self._pending) + len(piece) > _MAX_RECORD_BYTES:
                omitted_lines += 1
                omitted_bytes += len(self._pending) + len(piece) + newline
                self._pending.clear()
                self._dropping = not newline
            else:
                self._pending.extend(piece)
                if newline:
                    records.append(self._pending.decode("utf-8", errors="replace"))
                    self._pending.clear()
        return records, omitted_lines, omitted_bytes

    def _finish_record(self) -> list[str]:
        records = [self._pending.decode("utf-8", errors="replace")] if self._pending else []
        self._pending.clear()
        self._dropping = False
        return records

    def _remaining_bytes(self, session_id: str, *, prefer_latest: bool = False) -> int:
        """Account for both the open inode and a rotated replacement at shutdown."""
        if self._fd is None or self._capture is None:
            return 0
        info = os.fstat(self._fd)
        remaining = max(0, info.st_size - self._offset)
        directory_fd = _open_directory(self._bridge_dir)
        candidate: int | None = None
        try:
            if _read_capture(directory_fd) != self._capture:
                return remaining
            with contextlib.suppress(FileNotFoundError):
                candidate = _open_file(directory_fd, self._capture.filename)
            if candidate is None:
                return remaining
            replacement = os.fstat(candidate)
            if (replacement.st_dev, replacement.st_ino) == (info.st_dev, info.st_ino):
                return remaining
            if prefer_latest:
                # Spend the bounded final drain on the newest failure evidence.
                self._emit(
                    session_id, [], int(bool(self._pending)), remaining + len(self._pending)
                )
                self._reset_file()
                self._fd, candidate = candidate, None
                return replacement.st_size
            return remaining + replacement.st_size
        finally:
            if candidate is not None:
                os.close(candidate)
            os.close(directory_fd)

    def _emit(
        self,
        session_id: str,
        records: list[str],
        omitted_lines: int = 0,
        omitted_bytes: int = 0,
    ) -> None:
        if self._capture is None or not (records or omitted_lines or omitted_bytes):
            return
        snapshot = bounded_diagnostic_tail(records)
        text = snapshot["tail"]
        total_lines_omitted = cast("int", snapshot["lines_omitted"]) + omitted_lines
        total_bytes_omitted = cast("int", snapshot["bytes_omitted"]) + omitted_bytes
        self._lines_omitted += total_lines_omitted
        self._bytes_omitted += total_bytes_omitted
        self._truncated |= bool(snapshot["truncated"] or omitted_lines or omitted_bytes)
        _logger.info(
            "Claude diagnostic output; session=%s launch=%s offset=%d "
            "lines_omitted=%d bytes_omitted=%d\n%s",
            session_id,
            self._capture.launch_id,
            self._offset,
            total_lines_omitted,
            total_bytes_omitted,
            text,
            extra=debug_event(
                "harness_diagnostic_output",
                session_id=session_id,
                harness="claude-native",
                source_kind="claude_debug_log",
                launch_id=self._capture.launch_id,
                offset=self._offset,
                text=text,
                truncated=bool(snapshot["truncated"] or omitted_lines or omitted_bytes),
                lines_omitted=total_lines_omitted,
                bytes_omitted=total_bytes_omitted,
                tail_byte_limit=DIAGNOSTIC_TAIL_BYTES,
            ),
        )

    def _note_api_error(self, records: list[str]) -> None:
        if self._capture is None:
            return
        for record in reversed(records):
            match = _API_ERROR_RECORD.match(record.rstrip())
            if match is None:
                continue
            try:
                logged_at = datetime.fromisoformat(match["logged_at"]).timestamp()
            except ValueError:
                continue
            self._latest_api_error = _ApiErrorRecord(
                launch_id=self._capture.launch_id,
                attempt=int(match["attempt"]),
                status=int(match["status"]),
                # The record is already bounded by _MAX_RECORD_BYTES; clipping here would
                # cut a credential before sanitization can recognize its delimiter.
                error=match["error"],
                logged_at=logged_at,
            )
            return

    def rejected_api_error(
        self, *, status: int, attempt: int, shown: str, logged_after: float
    ) -> str | None:
        """
        Return Claude's full text for a retry row the pane cut, from this launch's log.

        A returned record is consumed, so it never describes a later row.

        :param status: HTTP status the row shows, e.g. ``403``.
        :param attempt: Attempt the row shows, e.g. ``3``.
        :param shown: The row's error text, e.g. ``"403 Budget…"``.
        :param logged_after: Unix time the turn's prompt was submitted; earlier
            records belong to another turn.
        :returns: The redacted full error of that same attempt, or ``None`` when the
            row is not cut or the newest logged attempt does not match it.
        """
        record = self._latest_api_error
        if (
            self._capture is None
            or record is None
            or record.launch_id != self._capture.launch_id
            or (record.status, record.attempt) != (status, attempt)
            or record.logged_at < logged_after
            or not _is_recent(record.logged_at)
            or not shown.endswith(_PANE_CUT_MARKER)
        ):
            return None
        prefix = shown.removesuffix(_PANE_CUT_MARKER).rstrip()
        if not prefix or not record.error.startswith(prefix):
            return None
        self._latest_api_error = None
        # Sanitize the whole record first; the cap then applies to the redacted text.
        error = sanitize_diagnostic_text(record.error)
        if len(error) > _MAX_API_ERROR_CHARS:
            error = (
                error[: _MAX_API_ERROR_CHARS - len(_PANE_CUT_MARKER)].rstrip() + _PANE_CUT_MARKER
            )
        return error

    def poll(self, session_id: str) -> None:
        """Export newly completed records without blocking on a pipe or unbounded input."""
        if self._closed or not harness_stderr_capture_enabled():
            return
        self._marker_present = self._file_present = None
        try:
            raw, previous, predecessor_bytes = self._read()
            records, omitted_lines, omitted_bytes = self._feed(raw)
            self._note_api_error([*previous, *records])
            self._emit(
                session_id, [*previous, *records], omitted_lines, omitted_bytes + predecessor_bytes
            )
        except Exception as exc:  # noqa: BLE001 — diagnostics cannot stop transcript forwarding
            self._update_health(exc)
        else:
            self._update_health()

    def close(self, session_id: str) -> None:
        """Drain a bounded final batch and flush a partial record only at the observed EOF."""
        if self._closed:
            return
        try:
            if harness_stderr_capture_enabled():
                self._remaining_bytes(session_id, prefer_latest=True)
                for _ in range(_CLOSE_READS):
                    self.poll(session_id)
                if self._fd is not None:
                    unread = self._remaining_bytes(session_id)
                    if unread:
                        self._emit(
                            session_id, [], int(bool(self._pending)), unread + len(self._pending)
                        )
                    else:
                        self._emit(session_id, self._finish_record())
                if self._health.get("diagnostic_capture_state") != "read_error":
                    self._update_health()
        except Exception as exc:  # noqa: BLE001 — cleanup must not replace the terminal's outcome
            self._update_health(exc)
        finally:
            with contextlib.suppress(OSError):
                self._reset_file()
            self._closed = True
