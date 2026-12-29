"""Shared JSON-RPC validation for MCP calls and early policy refusals."""

from typing import Any

from fastapi import Response

from omnigent.server.routes._sessions.helpers import _mcp_error_response


def validate_rpc_header(body: Any) -> Response | None:
    """Validate the request envelope without resolving its session or tool."""
    if not isinstance(body, dict):
        return _mcp_error_response(None, -32600, "Expected a JSON-RPC object")
    rpc_id = body.get("id")
    if body.get("jsonrpc") != "2.0" or (rpc_id is not None and type(rpc_id) not in (int, str)):
        return _mcp_error_response(None, -32600, "Invalid JSON-RPC request")
    return None


def validate_tool_call(params: dict[str, Any], rpc_id: Any) -> Response | None:
    """Validate the fields shared by ordinary calls and early target refusals."""
    if not isinstance(params.get("name"), str) or not params["name"]:
        return _mcp_error_response(rpc_id, -32602, "Expected a tool name")
    if not isinstance(params.get("arguments", {}), dict):
        return _mcp_error_response(rpc_id, -32602, "Expected object arguments")
    if "requestState" in params and not isinstance(params["requestState"], str):
        return _mcp_error_response(rpc_id, -32602, "Expected string requestState")
    if not isinstance(params.get("inputResponses", {}), dict):
        return _mcp_error_response(rpc_id, -32602, "Expected object inputResponses")
    return None
