"""Only the MCP client's own 403 / not-authorized errors read as a refused account."""

from __future__ import annotations

import pytest

from omnigent.inner.mcp_forbidden import mcp_forbidden_reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ("Streamable HTTP error: Error POSTing to endpoint: Forbidden", "Forbidden"),
        (
            "Error POSTing to endpoint (HTTP 403): ",
            "The server refused this account (HTTP 403).",
        ),
        (
            "Streamable HTTP error: Error POSTing to endpoint (HTTP 403): "
            '{"error": "Unauthorized (401)"}',
            '{"error": "Unauthorized (401)"}',
        ),
        (
            "Streamable HTTP error: Error POSTing to endpoint: User does not have the "
            "analysts role",
            "User does not have the analysts role",
        ),
        ("SSE error: Non-200 status code (403)", "The server refused this account (HTTP 403)."),
        # A status-naming prefix inside the server's body is not the client's status.
        (
            "Streamable HTTP error: Error POSTing to endpoint: Forbidden; proxy said "
            "Error POSTing to endpoint (HTTP 502): x",
            "Forbidden; proxy said Error POSTing to endpoint (HTTP 502): x",
        ),
        (
            "<tool_use_error>Error: MCP error -32003: Forbidden\nfor this tenant</tool_use_error>",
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
        # A status the client names decides, whatever the body says.
        "Error POSTing to endpoint (HTTP 401): forbidden",
        "Streamable HTTP error: Error POSTing to endpoint (HTTP 500): permission denied",
        "Error POSTing to endpoint (HTTP 404): Session not found (403)",
        "SSE error: Non-200 status code (429)",
        "Error POSTing to endpoint (HTTP 500): Error POSTing to endpoint: Forbidden",
        # A prefix inside the server's body does not override the client's status.
        "Streamable HTTP error: Error POSTing to endpoint (HTTP 500): "
        "upstream: SSE error: Forbidden",
        # Tools raise JSON-RPC errors for their own per-resource denials.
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
    reason = mcp_forbidden_reason("MCP error -32003: Forbidden " + "x" * 1000)
    assert reason is not None
    assert len(reason) == 300
