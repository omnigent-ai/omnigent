"""Hand a harness subprocess its session's project MCP disables when it spawns.

``claude-sdk`` and ``codex`` build their executors from the subprocess
environment, so each spawn gets the list in its own environment, never the
runner's. It is set whenever the process manager is about to spawn one (first
start, crash, model or policy change) from the session's init snapshot while that
is fresh, else from the server. A running subprocess keeps the list it started with.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from omnigent.mcp_disabled_servers import (
    MCP_PROJECT_DISABLED_ENV_VAR,
    project_entries_from_wire,
    server_key_entries,
)

if TYPE_CHECKING:
    import httpx

    from omnigent.runner.session_init_protocol import RunnerSessionInitEnvelope

#: Harnesses whose executors read the list from their subprocess environment.
SPAWN_ENV_HARNESSES = frozenset({"claude-sdk", "codex"})


async def with_project_mcp_disabled_spawn_env(
    spawn_env: dict[str, str] | None,
    *,
    harness: str,
    session_id: str,
    envelope: RunnerSessionInitEnvelope | None,
    server_carries: bool | None,
    server_client: httpx.AsyncClient | None,
) -> dict[str, str] | None:
    """Add the session's project MCP disables to the env of a subprocess about to spawn.

    :param envelope: The session's init envelope while it is still fresh, if any.
    :param server_carries: Whether the session's latest envelope carried the list;
        ``False`` (a server applying none) skips the server read, ``None`` is unknown.
    :returns: *spawn_env*, or a copy carrying the list.
    """
    if harness not in SPAWN_ENV_HARNESSES:
        return spawn_env
    if envelope is not None:
        entries = project_entries_from_wire(envelope.snapshot.mcp_project_disabled)
    elif server_carries is False:
        return spawn_env
    else:
        from omnigent.runner.native.orchestration import fetch_session_mcp_project_disabled

        entries = await fetch_session_mcp_project_disabled(server_client, session_id)
    return {
        **(spawn_env or {}),
        MCP_PROJECT_DISABLED_ENV_VAR: json.dumps(server_key_entries(entries)),
    }
