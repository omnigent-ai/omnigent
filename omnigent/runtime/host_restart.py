"""Runner-local host history and one-turn recovery context."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

from omnigent.harness_aliases import is_native_harness
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.install_ledger import atomic_write_json
from omnigent.native.owner_claim import current_boot_id
from omnigent.runtime.prompt import append_framework_instructions

_logger = logging.getLogger(__name__)
_EPHEMERAL_WARNING = (
    "; files under /tmp or other ephemeral paths may be gone. Rebuild anything you kept there."
)
HOST_RESTARTED_NOTICE = "This session's host restarted since the last turn" + _EPHEMERAL_WARNING
HOST_CHANGED_NOTICE = (
    "This session is running on a different host than last time" + _EPHEMERAL_WARNING
)
HOST_UNKNOWN_NOTICE = (
    "This session has prior activity, but its previous host and boot are unknown locally. "
    "The host may have restarted or the session may have moved; files under /tmp or other "
    "ephemeral paths may be gone. Check and rebuild anything you kept there."
)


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
    match = re.search(r"\{\s*sec\s*=\s*(\d+),\s*usec\s*=\s*(\d+)\s*\}", result.stdout)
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

    def initialized(self, session_id: str, *, has_prior_turns: bool) -> None:
        """Record a successful init once, leaving failed inits free to retry."""
        if session_id in self._initialized:
            return
        filename = hashlib.sha256(session_id.encode()).hexdigest() + ".json"
        path = self._directory / filename
        previous = None
        try:
            with path.open(encoding="utf-8") as handle:
                previous = json.loads(handle.read(4096))
            if (
                not isinstance(previous, dict)
                or "boot_id" not in previous
                or any(
                    value is not None and not isinstance(value, str) for value in previous.values()
                )
            ):
                previous = None
        except (OSError, UnicodeError, ValueError):
            pass
        notice = None
        if previous is None:
            if has_prior_turns:
                notice = HOST_UNKNOWN_NOTICE
        elif self._different(previous, "host_id"):
            notice = HOST_CHANGED_NOTICE
        elif self._different(previous, "boot_id"):
            notice = HOST_RESTARTED_NOTICE
        if notice:
            self._pending[session_id] = notice
        try:
            atomic_write_json(path, dict[str, object](self._identity))
        except OSError:
            _logger.warning("Could not save session host history", exc_info=True)
        self._initialized.add(session_id)

    def _different(self, previous: dict[str, Any], key: str) -> bool:
        return bool(previous.get(key) and self._identity.get(key)) and (
            previous[key] != self._identity[key]
        )

    def instructions(self, session_id: str) -> tuple[str, ...]:
        """Return pending framework instructions without consuming rejected input."""
        notice = self._pending.get(session_id)
        return (notice,) if notice else ()

    def accepted(self, session_id: str) -> None:
        """Consume context only after the harness has accepted a turn."""
        self._pending.pop(session_id, None)

    def observe(self, session_id: str, harness: str | None, event: dict[str, Any]) -> None:
        """Creation and refusal events do not prove the initiating input reached the agent."""
        event_type = event.get("type")
        response = event.get("response") or {}
        completed = event_type == "response.completed" and response.get("status") == "completed"
        produced_output = not is_native_harness(harness) and event_type in {
            "response.output_text.delta",
            "response.output_item.done",
        }
        if completed or produced_output:
            self.accepted(session_id)

    def apply(self, session_id: str, harness: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Compose transient turn context using existing instruction transports."""
        instructions = self.instructions(session_id)
        if not instructions:
            return body
        if harness in {"claude-native", "claude-sdk"}:
            notice = append_framework_instructions(None, instructions)
            return {**body, "content": self._with_notice(body.get("content"), notice or "")}
        if is_native_harness(harness) or harness == "hermes":
            return body
        return {
            **body,
            "instructions": append_framework_instructions(body.get("instructions"), instructions),
        }

    @staticmethod
    def _with_notice(content: Any, notice: str) -> list[dict[str, Any]]:
        if isinstance(content, str):
            content = [{"type": "input_text", "text": content}]
        blocks = list(content) if isinstance(content, list) else []
        for index in range(len(blocks) - 1, -1, -1):
            message = blocks[index]
            if isinstance(message, dict) and message.get("role") == "user":
                blocks[index] = {
                    **message,
                    "content": HostRestartNotices._with_notice(message.get("content"), notice),
                }
                return blocks
        return [*blocks, framework_text_notice_block(notice)]
