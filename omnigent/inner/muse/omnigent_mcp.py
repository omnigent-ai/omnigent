"""Expose Omnigent's builtin tools to a Muse MSP session.

Muse owns its own filesystem and shell tools. This bridge only adds Omnigent's
builtin tools (``sys_session_*``, ``sys_agent_*``, ``load_skill``, web tools,
and policy tools) as a session-scoped MCP server. It reuses the shared
``serve-mcp`` stdio relay: Muse spawns the relay as an MCP server, and the
relay forwards calls back into the harness turn's ``tool_executor`` so normal
Omnigent dispatch and policy enforcement apply.

The bridge is additive. If setup fails, Muse still runs without Omnigent
tools rather than failing the session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeToolRelay, ToolExecutor

logger = logging.getLogger(__name__)

type JsonObject = dict[str, Any]
_ENV_KILL_SWITCH = "OMNIGENT_MUSE_MCP"


def _mcp_enabled() -> bool:
    return os.environ.get(_ENV_KILL_SWITCH, "1").strip().lower() not in {"0", "false", "no"}


def _to_msp_mcp_servers(config: JsonObject) -> dict[str, JsonObject]:
    """Convert the shared stdio relay config into MSP ``session/start`` shape."""
    servers: dict[str, JsonObject] = {}
    raw_servers = config.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        return servers
    for name, spec in raw_servers.items():
        if not isinstance(name, str) or not isinstance(spec, dict):
            continue
        command = spec.get("command")
        if not isinstance(command, str) or not command:
            continue
        args = spec.get("args", [])
        env = spec.get("env", {})
        servers[name] = {
            "transport": "stdio",
            "command": command,
            "args": [str(arg) for arg in args] if isinstance(args, list) else [],
            "env": {str(key): str(value) for key, value in env.items()}
            if isinstance(env, dict)
            else {},
            # Muse keeps its own tools usable even when the additive Omnigent
            # bridge cannot start inside a restrictive sandbox.
            "mode": "optional",
            "framing": "auto",
        }
    return servers


class OmnigentMuseMcp:
    """Session-scoped Omnigent-tool relay and its MSP ``mcpServers`` config."""

    def __init__(self) -> None:
        self._relay: ClaudeNativeToolRelay | None = None
        self._bridge_dir: Path | None = None
        self._servers: dict[str, JsonObject] | None = None

    def session_start_servers(
        self,
        *,
        tools: list[JsonObject],
        tool_executor: ToolExecutor | None,
        loop: asyncio.AbstractEventLoop,
    ) -> dict[str, JsonObject]:
        """Return the MSP ``mcpServers`` object for ``session/start``.

        A missing tool executor or empty tool surface means the bridge is not
        ready yet, so the result is uncached and a later turn can retry. Setup
        failures cache an empty surface: MCP is additive and must not disable
        Muse itself.
        """
        if self._servers is not None:
            return self._servers
        if not _mcp_enabled():
            self._servers = {}
            return {}
        if tool_executor is None or not tools:
            return {}
        try:
            from omnigent.harnesses.claude_native.bridge import (
                build_mcp_config,
                prepare_acp_mcp_bridge_dir,
                start_tool_relay,
            )

            self._bridge_dir = prepare_acp_mcp_bridge_dir()
            self._relay = start_tool_relay(
                bridge_dir=self._bridge_dir,
                tools=list(tools),
                tool_executor=tool_executor,
                loop=loop,
            )
            self._servers = _to_msp_mcp_servers(build_mcp_config(self._bridge_dir))
            logger.info("Muse Omnigent MCP relay ready (%d builtin tools bridged)", len(tools))
            return self._servers
        except Exception as exc:  # noqa: BLE001 - additive MCP must not break Muse
            logger.warning(
                "Muse Omnigent MCP bridge setup failed; Muse runs without Omnigent tools: %s",
                exc,
            )
            self._servers = {}
            self._cleanup()
            return {}

    def update_tools(
        self,
        tools: list[JsonObject],
        tool_executor: ToolExecutor | None,
    ) -> None:
        """Refresh the relay's advertised tools for subsequent turns."""
        if self._relay is None or tool_executor is None:
            return
        try:
            self._relay.update_tools(list(tools), tool_executor)
        except Exception:
            logger.debug("Muse Omnigent MCP tool refresh failed", exc_info=True)

    def close(self) -> None:
        """Stop the relay HTTP server and remove its bridge directory."""
        self._cleanup()

    def _cleanup(self) -> None:
        if self._relay is not None:
            with contextlib.suppress(Exception):
                self._relay.close()
            self._relay = None
        if self._bridge_dir is not None:
            shutil.rmtree(self._bridge_dir, ignore_errors=True)
            self._bridge_dir = None
