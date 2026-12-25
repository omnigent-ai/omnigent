"""Bounds shared by live MCP runner and server responses."""

from __future__ import annotations

from collections.abc import Iterable

# Bound server-loop JSON decoding and per-server validation to a small snapshot.
MAX_LIVE_MCP_SERVERS = 100
MAX_LIVE_MCP_RESPONSE_BYTES = 16 * 1024
LIVE_MCP_LIMIT_DETAIL = (
    "MCP server status exceeds the size limit. Reduce the number or size of server names "
    "and try again."
)


class LiveMcpInventoryTooLarge(ValueError):
    """A complete live MCP inventory cannot fit within the response limits."""


def live_mcp_text_bytes(value: str) -> int:
    """Return bounded UTF-8 size before including text in a live MCP response."""
    if len(value) > MAX_LIVE_MCP_RESPONSE_BYTES:
        raise LiveMcpInventoryTooLarge()
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise LiveMcpInventoryTooLarge() from exc
    if size > MAX_LIVE_MCP_RESPONSE_BYTES:
        raise LiveMcpInventoryTooLarge()
    return size


def bounded_live_mcp_names(names: Iterable[str]) -> set[str]:
    """Collect distinct names without building an oversized live MCP inventory."""
    result: set[str] = set()
    total_bytes = 0
    for name in names:
        if len(name) > MAX_LIVE_MCP_RESPONSE_BYTES:
            raise LiveMcpInventoryTooLarge()
        if name in result:
            continue
        if len(result) >= MAX_LIVE_MCP_SERVERS:
            raise LiveMcpInventoryTooLarge()
        total_bytes += live_mcp_text_bytes(name)
        if total_bytes > MAX_LIVE_MCP_RESPONSE_BYTES:
            raise LiveMcpInventoryTooLarge()
        result.add(name)
    return result
