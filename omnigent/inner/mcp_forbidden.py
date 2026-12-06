"""Recognize an MCP server refusing a signed-in account, apart from a tool's own errors."""

from __future__ import annotations

import re

# Live status for a server that accepted the sign-in but refuses this account's calls.
MCP_FORBIDDEN_STATUS = "forbidden"

_REASON_MAX_CHARS = 300
_DEFAULT_REASON = "The server refused this account (HTTP 403)."

# Claude Code's wrapping of a failed tool call, which may precede the client's error.
_CLI_WRAPPER = re.compile(
    r"\s*(?:<tool_use_error>)?\s*(?:Error calling tool(?: \([^)\n]*\))?: )?(?:Error: )?"
)
# The MCP TypeScript client's own HTTP failures, as the CLI's bundled SDK words them:
#   "Streamable HTTP error: Error POSTing to endpoint: <body>" (status not named)
#   "Error POSTing to endpoint (HTTP 403): <body>"
#   "SSE error: Non-200 status code (403)"
#   "Streamable HTTP error: Server returned 403 after trying upscoping"
#   "Server returned 403 insufficient_scope after step-up re-authorization (...)"
#   "Insufficient scope: required "<scope>""
_CLIENT_ERROR = re.compile(
    r"(?:Streamable HTTP error: |SSE error: )?(?:"
    r"Error POSTing to endpoint(?: \(HTTP (?P<http>\d{3})\))?: ?"
    r"|Non-200 status code \((?P<sse>\d{3})\)"
    r"|Server returned (?P<upscope>403) after trying upscoping"
    r"|Server returned (?P<stepup>403) insufficient_scope after step-up re-authorization"
    r"(?: \([^)\n]*\))?"
    # The SDK's whole message, so a tool's own "Insufficient scope to ..." doesn't count.
    r"|(?P<scope>Insufficient scope)(?=(?:: required \"[^\"\n]*\")?\s*(?:</tool_use_error>)?\s*$)"
    r"(?::\s*)?"
    r")"
)
# Words of a refusal body, read only when the client's message omits the status.
_HTTP_REFUSAL = re.compile(
    r"\b(?:403|forbidden|insufficient[_ ]scope|access[_ ]denied|permission[_ ]denied"
    r"|not (?:authorized|permitted) to|(?:lacks?|does not have) (?:the )?(?:[\w-]+ )?"
    r"(?:access|permission|permissions|role|group))\b",
    re.IGNORECASE,
)
_TRAILING_TAG = re.compile(r"\s*</[A-Za-z_]+>\s*$")


def mcp_forbidden_reason(error: str) -> str | None:
    """The server's reason when *error* is an MCP server refusing the caller, else ``None``.

    Only the MCP client's own HTTP error, at the start of the CLI's message, counts.
    A tool's result text quoting such an error later on, and JSON-RPC errors, which
    tools also raise for per-resource denials, do not. A tool whose whole error text
    is such a message (a verbatim proxy) cannot be told apart and still counts.

    :param error: A failed MCP tool call's error text, e.g.
        ``"Error POSTing to endpoint (HTTP 403): Caller lacks the analysts role"``.
    :returns: The server's message, e.g. ``"Caller lacks the analysts role"``.
    """
    wrapper = _CLI_WRAPPER.match(error)
    start = wrapper.end() if wrapper is not None else 0
    client = _CLIENT_ERROR.match(error, start)
    if client is None:
        return None
    status = (
        client["http"]
        or client["sse"]
        or client["upscope"]
        or client["stepup"]
        or ("403" if client["scope"] else None)
    )
    detail = error[client.end() :]
    # A named status decides; a body's words count only when the client omits it.
    if status is not None:
        return _clean(detail) if status == "403" else None
    return _clean(detail) if _HTTP_REFUSAL.search(detail) else None


def _clean(detail: str) -> str:
    detail = _TRAILING_TAG.sub("", detail)
    text = " ".join("".join(c if c.isprintable() else " " for c in detail).split())
    return text[:_REASON_MAX_CHARS] or _DEFAULT_REASON
