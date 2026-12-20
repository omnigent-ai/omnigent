"""Runner-local host history and one-turn recovery context."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

from omnigent.harness_aliases import is_native_harness
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.install_ledger import atomic_write_json
from omnigent.native.owner_claim import current_boot_id
from omnigent.runtime.prompt import append_framework_instructions

_logger = logging.getLogger(__name__)
_EPHEMERAL_WARNING = (
    ". Anything under /tmp or other ephemeral paths may be gone and won't come back; "
    "rebuild it now rather than waiting for it. Keep anything that must survive a restart "
    "in the workspace, the session's own identity area or a pushed branch."
)
HOST_RESTARTED_NOTICE = "This session's host restarted since the last turn" + _EPHEMERAL_WARNING
HOST_CHANGED_NOTICE = (
    "This session is running on a different host than last time" + _EPHEMERAL_WARNING
)
HOST_UNKNOWN_NOTICE = (
    "This session has prior activity, but its previous host and boot are unknown locally; "
    "the host may have restarted or moved" + _EPHEMERAL_WARNING
)
_NOTICE_TEXT = {
    "restarted": HOST_RESTARTED_NOTICE,
    "changed": HOST_CHANGED_NOTICE,
    "unknown": HOST_UNKNOWN_NOTICE,
}


def _macos_boot_id() -> str | None:
    """Read and normalize the macOS boot time with a bounded probe."""
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            check=True,
            timeout=1.0,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    return _parse_macos_boot_id(result.stdout)


def _parse_macos_boot_id(output: str) -> str | None:
    """Normalize the numeric fields of sysctl's boot time."""
    match = re.search(r"\{\s*sec\s*=\s*(\d+),\s*usec\s*=\s*(\d+)\s*\}", output)
    if match is None:
        return None
    seconds, microseconds = map(int, match.groups())
    return f"{seconds}:{microseconds:06d}" if microseconds < 1_000_000 else None


@cache
def runner_boot_id() -> str | None:
    """Read the boot identity once in this runner, with a bounded macOS probe."""
    if sys.platform == "darwin":
        return _macos_boot_id()
    return current_boot_id()


class HostRestartNotices:
    """Remember successful starts and retain their notice until input is accepted."""

    def __init__(self, directory: Path, *, host_id: str | None, boot_id: str | None) -> None:
        self._directory = directory
        self._identity = {"boot_id": boot_id}
        if host_id:
            self._identity["host_id"] = host_id
        self._initialized: set[str] = set()
        self._pending: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    def _path(self, session_id: str) -> Path:
        filename = hashlib.sha256(session_id.encode()).hexdigest() + ".json"
        return self._directory / filename

    def _read_marker(self, session_id: str) -> dict[str, Any] | None:
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(self._path(session_id), flags), "rb") as handle:
                opened = os.fstat(handle.fileno())
                if not stat.S_ISREG(opened.st_mode) or opened.st_size > 4096:
                    return None
                previous = json.loads(handle.read(4096))
            if (
                not isinstance(previous, dict)
                or "boot_id" not in previous
                or any(
                    value is not None and not isinstance(value, str) for value in previous.values()
                )
            ):
                return None
            return previous
        except (OSError, UnicodeError, ValueError):
            return None

    def _write_marker(self, session_id: str, pending: str | None) -> None:
        payload = dict[str, object](self._identity)
        if pending:
            payload["pending"] = pending
        try:
            atomic_write_json(self._path(session_id), payload)
        except OSError:
            _logger.warning("Could not save session host history", exc_info=True)

    @staticmethod
    def _can_deliver(harness: str | None) -> bool:
        return (
            harness is not None
            and harness not in {"hermes", "kimi"}
            and (harness == "claude-native" or not is_native_harness(harness))
        )

    async def initialized(
        self, session_id: str, *, harness: str | None, has_prior_turns: bool
    ) -> None:
        """Record a successful init once, retaining undelivered context across restarts."""
        async with self._lock(session_id):
            if session_id in self._initialized:
                return
            previous = await to_thread_joined(self._read_marker, session_id)
            pending = None
            if self._can_deliver(harness):
                if previous is None:
                    pending = "unknown" if has_prior_turns else None
                elif self._different(previous, "host_id"):
                    pending = "changed"
                elif self._different(previous, "boot_id"):
                    pending = "restarted"
                elif previous.get("pending") in _NOTICE_TEXT:
                    pending = previous["pending"]
            await to_thread_joined(self._write_marker, session_id, pending)
            if pending:
                self._pending[session_id] = pending
            self._initialized.add(session_id)

    def _different(self, previous: dict[str, Any], key: str) -> bool:
        return bool(previous.get(key) and self._identity.get(key)) and (
            previous[key] != self._identity[key]
        )

    def instructions(self, session_id: str) -> tuple[str, ...]:
        """Return pending framework instructions without consuming rejected input."""
        notice = _NOTICE_TEXT.get(self._pending.get(session_id, ""))
        return (notice,) if notice else ()

    async def accepted(self, session_id: str, *, carried_notice: str | None) -> None:
        """Consume context only after a turn carrying this notice has been accepted."""
        async with self._lock(session_id):
            if carried_notice is not None and self._pending.get(session_id) == carried_notice:
                self._pending.pop(session_id)
                await to_thread_joined(self._write_marker, session_id, None)

    async def observe(
        self,
        session_id: str,
        harness: str | None,
        event: dict[str, Any],
        *,
        carried_notice: str | None = None,
    ) -> None:
        """Creation and refusal events do not prove the initiating input reached the agent."""
        if not self._can_deliver(harness) or session_id not in self._pending:
            return
        event_type = event.get("type")
        response = event.get("response") or {}
        completed = event_type == "response.completed" and response.get("status") == "completed"
        produced_output = not is_native_harness(harness) and event_type in {
            "response.output_text.delta",
            "response.output_item.done",
        }
        if completed or produced_output:
            await self.accepted(session_id, carried_notice=carried_notice)

    async def delete(self, session_id: str) -> None:
        """Remove local history after the runner has stopped a deleted session."""
        async with self._lock(session_id):
            self._pending.pop(session_id, None)
            self._initialized.discard(session_id)
            try:
                await to_thread_joined(self._path(session_id).unlink, missing_ok=True)
            except OSError:
                _logger.warning("Could not remove session host history", exc_info=True)

    async def apply(
        self, session_id: str, harness: str | None, body: dict[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        """Return the composed turn and the notice kind carried by its existing transport."""
        # Recovery turns can start while the initialization's marker write is finishing.
        async with self._lock(session_id):
            instructions = self.instructions(session_id)
            carried_notice = self._pending.get(session_id)
        if not instructions or not self._can_deliver(harness):
            return body, None
        if harness in {"claude-native", "claude-sdk"}:
            notice = append_framework_instructions(None, instructions)
            return {
                **body,
                "content": self._with_notice(
                    body.get("content"), notice or "", current_turn=harness == "claude-sdk"
                ),
            }, carried_notice
        return {
            **body,
            "instructions": append_framework_instructions(body.get("instructions"), instructions),
        }, carried_notice

    @staticmethod
    def _with_notice(
        content: Any, notice: str, *, current_turn: bool = False
    ) -> list[dict[str, Any]]:
        if isinstance(content, str):
            content = [{"type": "input_text", "text": content}]
        blocks = list(content) if isinstance(content, list) else []
        if current_turn:
            latest_message = next(
                (
                    block
                    for block in reversed(blocks)
                    if isinstance(block, dict) and "role" in block
                ),
                None,
            )
            if latest_message is not None and latest_message.get("role") != "user":
                # SDK hooks read the trailing user run, even when recovery ends in tool history.
                return [
                    *blocks,
                    {
                        "type": "message",
                        "role": "user",
                        "content": [framework_text_notice_block(notice)],
                    },
                ]
        for index in range(len(blocks) - 1, -1, -1):
            message = blocks[index]
            if isinstance(message, dict) and message.get("role") == "user":
                blocks[index] = {
                    **message,
                    "content": HostRestartNotices._with_notice(message.get("content"), notice),
                }
                return blocks
        return [*blocks, framework_text_notice_block(notice)]
