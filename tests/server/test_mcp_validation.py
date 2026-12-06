"""Protocol validation stays identical for normal calls and early refusals."""

import json
from typing import Any

import pytest

from omnigent.server.mcp_validation import validate_rpc_header, validate_tool_call


@pytest.mark.parametrize("rpc_id", [None, 0, "request"])
def test_valid_envelopes_and_optional_call_fields(rpc_id: Any) -> None:
    assert validate_rpc_header({"jsonrpc": "2.0", "id": rpc_id}) is None
    assert validate_tool_call({"name": "read"}, rpc_id) is None
    assert (
        validate_tool_call(
            {"name": "read", "arguments": {}, "requestState": "state", "inputResponses": {}},
            rpc_id,
        )
        is None
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ([], "Expected a JSON-RPC object"),
        ({}, "Invalid JSON-RPC request"),
        ({"jsonrpc": "1.0"}, "Invalid JSON-RPC request"),
        ({"jsonrpc": "2.0", "id": True}, "Invalid JSON-RPC request"),
        ({"jsonrpc": "2.0", "id": []}, "Invalid JSON-RPC request"),
    ],
)
def test_invalid_headers_have_no_response_id(body: Any, message: str) -> None:
    error = validate_rpc_header(body)
    assert error is not None
    assert json.loads(error.body) == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": message},
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"name": ""}, "Expected a tool name"),
        ({"name": []}, "Expected a tool name"),
        ({"arguments": []}, "Expected object arguments"),
        ({"requestState": False}, "Expected string requestState"),
        ({"inputResponses": []}, "Expected object inputResponses"),
    ],
)
def test_invalid_call_fields_keep_the_request_id(changes: dict[str, Any], message: str) -> None:
    error = validate_tool_call({"name": "read", **changes}, "request")
    assert error is not None
    assert json.loads(error.body) == {
        "jsonrpc": "2.0",
        "id": "request",
        "error": {"code": -32602, "message": message},
    }
