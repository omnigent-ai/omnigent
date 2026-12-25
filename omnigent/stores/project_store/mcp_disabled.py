"""A project's MCP server disables, stored as one preference row of the project owner.

The row is ``project_mcp_disabled:<project_id>`` in the owner's ``preferences``
namespace, not ``projects.config``: a project update rebuilds that config from
the client's document, so a client that omits the key would erase it.
Version 1 holds ``{"version": 1, "disabled": [{harness, server, plugin?}]}``.
Every read revalidates, so a malformed or oversized row reads as no disables.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnigent.mcp_disabled_servers import ServerKey

PROJECT_MCP_DISABLED_KEY_PREFIX = "project_mcp_disabled:"
PROJECT_MCP_DISABLED_VERSION = 1
#: Most disabled servers one project stores.
PROJECT_MCP_DISABLED_MAX_ENTRIES = 200
PROJECT_MCP_DISABLED_MAX_BYTES = 64 * 1024
# ``preferences.key`` is a 128-character column.
_PREFERENCE_KEY_MAX_LENGTH = 128


class ProjectMcpDisabledLimitError(ValueError):
    """Saving would exceed the per-project entry or size cap."""


def project_mcp_disabled_key(project_id: str) -> str:
    """The preference key for *project_id*.

    :raises ValueError: If the key would not fit the preference key column.
    """
    key = f"{PROJECT_MCP_DISABLED_KEY_PREFIX}{project_id}"
    if len(key) > _PREFERENCE_KEY_MAX_LENGTH:
        raise ValueError("project id too long for an MCP preference key")
    return key


def parse_project_mcp_disabled(raw: str | None) -> list[ServerKey]:
    """The valid, deduplicated keys in a stored value; anything unreadable reads as none."""
    from omnigent.mcp_disabled_servers import parse_server_keys

    if not raw or len(raw) > PROJECT_MCP_DISABLED_MAX_BYTES:
        return []
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    if (
        not isinstance(document, dict)
        or type(document.get("version")) is not int
        or document.get("version") != PROJECT_MCP_DISABLED_VERSION
    ):
        return []
    return parse_server_keys(document.get("disabled"))[:PROJECT_MCP_DISABLED_MAX_ENTRIES]


def serialize_project_mcp_disabled(entries: Sequence[ServerKey]) -> str:
    """The stored value for *entries*.

    :raises ProjectMcpDisabledLimitError: Past the entry or byte cap.
    """
    from omnigent.mcp_disabled_servers import server_key_entries

    if len(entries) > PROJECT_MCP_DISABLED_MAX_ENTRIES:
        raise ProjectMcpDisabledLimitError("too many disabled MCP servers for one project")
    value = json.dumps(
        {"version": PROJECT_MCP_DISABLED_VERSION, "disabled": server_key_entries(entries)},
        separators=(",", ":"),
    )
    if len(value) > PROJECT_MCP_DISABLED_MAX_BYTES:
        raise ProjectMcpDisabledLimitError("disabled MCP servers exceed the project size limit")
    return value
