"""Recognize an MCP server refusing a signed-in account, apart from a tool's own errors."""

from __future__ import annotations

import re

# Live status for a server that accepted the sign-in but refuses this account's calls.
MCP_FORBIDDEN_STATUS = "forbidden"

_REASON_MAX_CHARS = 300
_DEFAULT_REASON = "The server refused this account (HTTP 403)."

# Prefixes the MCP client gives an HTTP failure, with the status when it names one.
# A tool's own result never carries them.
_TRANSPORT_ERROR = re.compile(
    r"(?:Streamable HTTP error|SSE error|Error POSTing to endpoint)"
    r"(?:\s*\(HTTP (?P<http>\d{3})\))?:\s*(?:Non-200 status code \((?P<sse>\d{3})\))?",
    re.IGNORECASE,
)
# The MCP client's form for a JSON-RPC error reply. Tools also raise these for
# their own per-resource denials, so only an explicit forbidden counts.
_RPC_ERROR = re.compile(r"MCP error -?\d+:\s*")
_RPC_REFUSAL = re.compile(r"\b(?:403|forbidden|insufficient[_ ]scope)\b", re.IGNORECASE)
# Words of an HTTP refusal body when the client's message omits the status.
_HTTP_REFUSAL = re.compile(
    r"\b(?:403|forbidden|insufficient[_ ]scope|access[_ ]denied|permission[_ ]denied"
    r"|not (?:authorized|permitted) to|(?:lacks?|does not have) (?:the )?(?:[\w-]+ )?"
    r"(?:access|permission|permissions|role|group))\b",
    re.IGNORECASE,
)
_TRAILING_TAG = re.compile(r"\s*</[A-Za-z_]+>\s*$")


def mcp_forbidden_reason(error: str) -> str | None:
    """The server's reason when *error* is an MCP server refusing the caller, else ``None``.

    Only the MCP client's HTTP and JSON-RPC error forms count, so a tool reporting
    an upstream ``403`` in its own result does not.

    :param error: A failed MCP tool call's error text, e.g.
        ``"Streamable HTTP error: Error POSTing to endpoint: Forbidden"``.
    :returns: The server's message, e.g. ``"Forbidden"``.
    """
    transport = _TRANSPORT_ERROR.search(error)
    rpc = _RPC_ERROR.search(error)
    # A JSON-RPC error quoting a transport failure is a tool reporting a downstream call.
    if transport is not None and (rpc is None or transport.start() < rpc.start()):
        # The client chains its prefixes back to back, e.g. "Streamable HTTP error: Error
        # POSTing ...: "; any later prefix is the server's body and names no status here.
        status = transport["http"] or transport["sse"]
        detail = error[transport.end() :]
        while (nested := _TRANSPORT_ERROR.match(detail)) is not None and nested.end():
            status = status or nested["http"] or nested["sse"]
            detail = detail[nested.end() :]
        # A named status decides; a body's words only count when the client omits it.
        if status is not None:
            return _clean(detail) if status == "403" else None
        return _clean(detail) if _HTTP_REFUSAL.search(detail) else None
    if rpc is None:
        return None
    detail = error[rpc.end() :]
    if transport is not None:
        return None
    return _clean(detail) if _RPC_REFUSAL.search(detail) else None


def _clean(detail: str) -> str:
    detail = _TRAILING_TAG.sub("", detail)
    text = " ".join("".join(c if c.isprintable() else " " for c in detail).split())
    return text[:_REASON_MAX_CHARS] or _DEFAULT_REASON
