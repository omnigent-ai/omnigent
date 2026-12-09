"""Only the MCP client's own HTTP 403, as Claude Code reports it, reads as a refused account."""

from __future__ import annotations

import pytest

from omnigent.inner.mcp_forbidden import mcp_forbidden_reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        # A real 403 is read from a status-bearing form, whatever its body says.
        (
            "Error POSTing to endpoint (HTTP 403): ",
            "The server refused this account (HTTP 403).",
        ),
        (
            "Error POSTing to endpoint (HTTP 403): Team membership required",
            "Team membership required",
        ),
        (
            "Streamable HTTP error: Error POSTing to endpoint (HTTP 403): "
            '{"error": "Unauthorized (401)"}',
            '{"error": "Unauthorized (401)"}',
        ),
        ("SSE error: Non-200 status code (403)", "The server refused this account (HTTP 403)."),
        (
            "Streamable HTTP error: Server returned 403 after trying upscoping",
            "The server refused this account (HTTP 403).",
        ),
        (
            "Server returned 403 insufficient_scope after step-up re-authorization "
            "(retry limit 1 reached)",
            "The server refused this account (HTTP 403).",
        ),
        ('Insufficient scope: required "crm.read"', 'required "crm.read"'),
        # Claude Code wraps a failed call's error for the model.
        (
            "<tool_use_error>Error calling tool (mcp__crm__lookup): Error POSTing to endpoint "
            "(HTTP 403): Caller lacks the sales role</tool_use_error>",
            "Caller lacks the sales role",
        ),
        (
            "<tool_use_error>Error calling tool (mcp__crm__lookup): SSE error: Non-200 status "
            "code (403)</tool_use_error>",
            "The server refused this account (HTTP 403).",
        ),
        (
            "<tool_use_error>Error: Error POSTing to endpoint (HTTP 403): Forbidden\nfor this "
            "tenant</tool_use_error>",
            "Forbidden for this tenant",
        ),
    ],
)
def test_client_refusals_carry_the_servers_reason(error: str, reason: str) -> None:
    assert mcp_forbidden_reason(error) == reason


@pytest.mark.parametrize(
    "error",
    [
        # A tool reporting its own upstream's refusal is the tool's business.
        "GitHub API returned 403 Forbidden for repo acme/app",
        '{"error": "forbidden"}',
        # The status-less streamable-HTTP form reads the same for a 403 and a 500, so
        # its body never makes a refusal, e.g. a 500 reporting an upstream's denial.
        "Streamable HTTP error: Error POSTing to endpoint: Upstream returned 403 Forbidden",
        "Streamable HTTP error: Error POSTing to endpoint: Forbidden",
        "Streamable HTTP error: Error POSTing to endpoint: ",
        # The newer streamable transport drops the prefix and still names no status.
        "Error POSTing to endpoint: Forbidden",
        "<tool_use_error>Error calling tool (mcp__x__y): Error POSTing to endpoint: Forbidden"
        "</tool_use_error>",
        "Streamable HTTP error: Error POSTing to endpoint: Forbidden; proxy said "
        "Error POSTing to endpoint (HTTP 403): x",
        # A status the client names decides, whatever the body says.
        "Error POSTing to endpoint (HTTP 401): forbidden",
        "Streamable HTTP error: Error POSTing to endpoint (HTTP 500): permission denied",
        "Error POSTing to endpoint (HTTP 404): Session not found (403)",
        "SSE error: Non-200 status code (429)",
        # Only the SSE transport's own prefix makes this status the client's.
        "Non-200 status code (403)",
        "<tool_use_error>Error: Non-200 status code (403)</tool_use_error>",
        "Error POSTing to endpoint (HTTP 500): Error POSTing to endpoint: Forbidden",
        # A prefix inside the server's body does not override the client's status.
        "Streamable HTTP error: Error POSTing to endpoint (HTTP 500): "
        "upstream: SSE error: Forbidden",
        # A tool's own scope wording, unlike the SDK's whole "Insufficient scope" message.
        "Insufficient scope to read this file",
        "Error calling tool (mcp__gh__x): Insufficient scope: token lacks repo",
        "Insufficient scope.",
        # A tool's own text quoting a client error from a call of its own.
        "Upstream request failed: Error POSTing to endpoint (HTTP 403): Forbidden",
        "<tool_use_error>Error calling tool (mcp__proxy__get): upstream said "
        "Streamable HTTP error: Error POSTing to endpoint: Forbidden</tool_use_error>",
        # Tools raise JSON-RPC errors for their own per-resource denials, so none count.
        "MCP error -32603: Forbidden: path outside allowed directories",
        "MCP error -32003: Forbidden",
        "MCP error -32603: Permission denied: /etc/shadow",
        "MCP error -32602: Access denied - path outside allowed directories: /root",
        "MCP error -32603: User is not authorized to view repo acme/app",
        "MCP error -32603: proxied call failed: Error POSTing to endpoint (HTTP 403): nope",
        "Streamable HTTP error: Error POSTing to endpoint: Internal Server Error",
        "MCP error -32602: Parameter path is not allowed to be empty",
        "MCP error -32001: Request timed out",
        "",
    ],
)
def test_other_errors_are_not_refusals(error: str) -> None:
    assert mcp_forbidden_reason(error) is None


def test_reason_is_bounded() -> None:
    reason = mcp_forbidden_reason("Error POSTing to endpoint (HTTP 403): " + "x" * 1000)
    assert reason is not None
    assert len(reason) == 300
