"""Send a relay call to the server's ask-only MCP path, which an older server lacks.

A Pi session in ``ask`` mode sends the bridged tools its hook skips through the runner
relay with this bound. The server's ask-only path runs a call only when its engine
holds the Pi guard, and an older server answers it with 404, so the call never runs
without the server having checked it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

#: Appended to a tool's MCP path, e.g. ``/v1/sessions/{id}/mcp/pi-ask``.
PI_ASK_MCP_PATH_SUFFIX = "/pi-ask"

_ask_only: ContextVar[bool] = ContextVar("ask_only_mcp_calls", default=False)


@contextmanager
def ask_only_mcp_calls() -> Iterator[None]:
    """Send the MCP tool calls made in this context to the ask-only path."""
    token = _ask_only.set(True)
    try:
        yield
    finally:
        _ask_only.reset(token)


def ask_only_mcp_path(path: str) -> str:
    """
    The MCP path a tool call in this context posts to.

    :param path: The tool's usual MCP path, e.g. ``"/v1/factory/mcp"``.
    :returns: *path* with :data:`PI_ASK_MCP_PATH_SUFFIX` when bound, else *path*.
    """
    return f"{path}{PI_ASK_MCP_PATH_SUFFIX}" if _ask_only.get() else path
