"""Run Claude Code's own ``/mcp enable|disable|reconnect <name>`` in a live claude-native pane.

Claude Code applies these inline subcommands without opening its menu and, when
idle, records the command and its ``<local-command-stdout>`` reply in the
transcript. Enable and disable persist to the project's ``disabledMcpServers``
in Claude's global config, which is also where the current state is read back.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from omnigent.harnesses.claude_native.bridge import (
    _read_json_file,
    _transcript_timestamp,
    _write_json_file,
    claude_global_config_path,
    inject_slash_command,
    open_transcript,
    read_transcript_path,
    sandboxed_transcript_root,
    stat_transcript,
    transcript_read_cycle,
)
from omnigent.live_mcp_limits import (
    MAX_LIVE_MCP_SERVERS,
    LiveMcpInventoryTooLarge,
    bounded_live_mcp_names,
)
from omnigent.mcp_disabled_servers import _canonical_git_root

_logger = logging.getLogger(__name__)

McpAction = Literal["enable", "disable", "reconnect"]

MCP_LAUNCH_CONTEXT_FILE = "mcp-launch-context.json"
_MAX_SERVER_NAME_LENGTH = 256
_RESULT_POLL_S = 0.2


class McpServerNameInvalid(ValueError):
    """The name cannot be typed safely as one ``/mcp`` argument."""


class McpPaneBusy(RuntimeError):
    """A turn started before the command could be typed."""


class McpCommandUnconfirmed(RuntimeError):
    """Claude Code did not record a reply to the command in time."""


@dataclass(frozen=True)
class McpCommandReply:
    """Claude Code's reply to one inline ``/mcp`` command.

    :param text: The ``<local-command-stdout>`` text, e.g.
        ``'MCP server "docs" disabled'``.
    """

    text: str

    @property
    def unknown_server(self) -> bool:
        return self.text.rstrip(".").endswith("not found")

    @property
    def reconnected(self) -> bool:
        return self.text.startswith("Successfully reconnected to ")


def validate_mcp_server_name(name: str) -> str:
    """Return *name* when it can be typed as the rest of a ``/mcp`` command line.

    :raises McpServerNameInvalid: For an empty, overlong, padded or control-character name.
    """
    if not name or name != name.strip():
        raise McpServerNameInvalid("MCP server name must be non-empty without surrounding spaces")
    if len(name) > _MAX_SERVER_NAME_LENGTH:
        raise McpServerNameInvalid("MCP server name is too long")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in name):
        raise McpServerNameInvalid("MCP server name contains a control character")
    return name


def claude_project_config_key(cwd: Path) -> str:
    """Return the ``projects`` key Claude Code uses for MCP choices made in *cwd*.

    Claude keys them by the canonical git root (a linked worktree maps to its main
    checkout), else by the directory itself.
    """
    return str((_canonical_git_root(cwd) or cwd).resolve())


def record_mcp_launch_context(bridge_dir: Path, *, cwd: Path, env: Mapping[str, str]) -> None:
    """Remember where this launch's Claude Code keeps its MCP enable/disable choices."""
    _write_json_file(
        bridge_dir / MCP_LAUNCH_CONTEXT_FILE,
        {
            "config_path": str(claude_global_config_path(cwd, env)),
            "project_key": claude_project_config_key(cwd),
        },
    )


def read_disabled_mcp_servers(bridge_dir: Path) -> frozenset[str] | None:
    """Return the server names Claude Code has disabled for this session's project.

    :returns: The names, or ``None`` when the launch context or config is unreadable.
    :raises LiveMcpInventoryTooLarge: When the saved list cannot fit in a live status response.
    """
    context = _read_json_file(bridge_dir / MCP_LAUNCH_CONTEXT_FILE)
    config_path = context.get("config_path")
    project_key = context.get("project_key")
    if not isinstance(config_path, str) or not isinstance(project_key, str):
        return None
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError):
        _logger.warning("Could not read Claude's MCP choices from %s", config_path, exc_info=True)
        return None
    projects = config.get("projects") if isinstance(config, dict) else None
    project = projects.get(project_key) if isinstance(projects, dict) else None
    disabled = project.get("disabledMcpServers") if isinstance(project, dict) else None
    if not isinstance(disabled, list):
        return frozenset()
    if len(disabled) > MAX_LIVE_MCP_SERVERS:
        raise LiveMcpInventoryTooLarge()
    return frozenset(bounded_live_mcp_names(name for name in disabled if isinstance(name, str)))


def run_mcp_command(
    bridge_dir: Path,
    action: McpAction,
    name: str,
    *,
    reply_timeout_s: float,
    ready_timeout_s: float,
    before_input: Callable[[], None] | None = None,
    on_input_finished: Callable[[], None] | None = None,
) -> McpCommandReply:
    """Type ``/mcp <action> <name>`` into the pane and wait for Claude Code's reply.

    :param bridge_dir: The session's claude-native bridge directory.
    :param action: ``"enable"``, ``"disable"`` or ``"reconnect"``.
    :param name: Claude Code's name for the server, e.g. ``"plugin:tools:docs"``.
    :param reply_timeout_s: Seconds to wait for the transcript reply, e.g. ``45.0``.
    :param ready_timeout_s: Cap on waiting for the input box, e.g. ``9.0``.
    :param before_input: Optional guard checked after the input box becomes ready.
    :param on_input_finished: Called when the pane injection finishes or fails.
    :raises McpServerNameInvalid: For a name that cannot be typed safely.
    :raises McpCommandUnconfirmed: When no reply was recorded in time, e.g. the
        command ran mid-turn, where Claude Code shows it only in the footer.
    :raises RuntimeError: When the bridge could not type the command; see
        :func:`inject_slash_command`.
    """
    validate_mcp_server_name(name)
    # One root lookup for the path check and the confined reads below.
    with transcript_read_cycle(bridge_dir):
        transcript_path = read_transcript_path(bridge_dir)
        transcript_root = sandboxed_transcript_root(bridge_dir)
    offset = (
        _transcript_size(transcript_path, transcript_root) if transcript_path is not None else None
    )
    input_time: float | None = None

    def prepare_input() -> None:
        nonlocal input_time
        if before_input is not None:
            before_input()
        if offset is None:
            input_time = time.time()

    try:
        inject_slash_command(
            bridge_dir,
            command=f"/mcp {action} {name}",
            timeout_s=1.0,
            ready_timeout_s=ready_timeout_s,
            before_input=prepare_input,
        )
    finally:
        if on_input_finished is not None:
            on_input_finished()
    if offset is None and input_time is None:
        raise McpCommandUnconfirmed(f"Claude Code did not report a result for /mcp {action}")
    deadline = time.monotonic() + reply_timeout_s
    while True:
        if offset is None:
            transcript_path = read_transcript_path(bridge_dir) or transcript_path
        if transcript_path is not None:
            reply = find_mcp_command_reply(
                transcript_path,
                f"{action} {name}",
                offset=offset if offset is not None else 0,
                not_before=input_time if offset is None else None,
                transcript_root=transcript_root,
            )
            if reply is not None:
                return reply
        if time.monotonic() >= deadline:
            raise McpCommandUnconfirmed(f"Claude Code did not report a result for /mcp {action}")
        time.sleep(_RESULT_POLL_S)


def _transcript_size(transcript_path: Path, transcript_root: Path | None) -> int | None:
    try:
        return stat_transcript(transcript_path, transcript_root).st_size
    except FileNotFoundError:
        return None
    except OSError:
        if transcript_root is None:
            raise
        return None


def find_mcp_command_reply(
    transcript_path: Path,
    arguments: str,
    *,
    offset: int,
    not_before: float | None = None,
    transcript_root: Path | None = None,
) -> McpCommandReply | None:
    """Find the reply to ``/mcp <arguments>`` recorded after byte *offset*.

    :param transcript_path: Claude transcript JSONL path.
    :param arguments: The typed arguments, e.g. ``"disable docs"``.
    :param offset: Transcript size in bytes before the command was typed.
    :param not_before: When set, require command records strictly after this
        Unix time, e.g. ``1779922393.2``.
    :param transcript_root: A sandboxed session's transcript root, which confines the
        read; one it refuses reads as no reply yet.
    :returns: The reply, or ``None`` when it is not recorded yet.
    """
    try:
        with open_transcript(transcript_path, transcript_root) as handle:
            handle.seek(offset)
            data = handle.read()
    except FileNotFoundError:
        return None
    except OSError:
        if transcript_root is None:
            raise
        return None
    command_seen = False
    # Records end in ``\n`` only; ``str.splitlines`` would also split inside them.
    for raw_line in data.split(b"\n"):
        record = _record(raw_line)
        content = None if record is None else _record_content(record)
        if record is None or content is None:
            continue
        # A reply belongs to the latest command, so another one in between ends the match.
        if "<command-name>" in content:
            command_seen = (
                "<command-name>/mcp</command-name>" in content
                and f"<command-args>{arguments}</command-args>" in content
                and _recorded_since(record, not_before)
            )
            continue
        if not command_seen:
            continue
        start = content.find("<local-command-stdout>")
        end = content.find("</local-command-stdout>")
        if start != -1 and end > start:
            return McpCommandReply(content[start + len("<local-command-stdout>") : end].strip())
    return None


def _record(raw_line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(raw_line)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _recorded_since(record: dict[str, Any], not_before: float | None) -> bool:
    if not_before is None:
        return True
    timestamp = _transcript_timestamp(record.get("timestamp"))
    return timestamp is not None and timestamp > not_before


def _record_content(record: dict[str, Any]) -> str | None:
    # Idle local commands are ``user`` records; some versions write ``system`` ones.
    content = record.get("content")
    message = record.get("message")
    if content is None and isinstance(message, dict):
        content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return content if isinstance(content, str) else None
