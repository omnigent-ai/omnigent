"""A minimal stdio MCP server for the DeepSeek Harness live smoke.

One tool, ``omni_echo``, so a real ``dsh --profile sdk`` can discover and call
a bridged Omnigent-style tool over the transport the session overlay declares.
Run as ``python -I tests/e2e/_deepseek_mock_mcp.py``.
"""

from __future__ import annotations

import json
import sys
from typing import Any

_PROTOCOL_VERSION = "2024-11-05"
_TOOL = {
    "name": "omni_echo",
    "description": "Echo a message back, standing in for an Omnigent tool.",
    "inputSchema": {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": [],
    },
}


def _send(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _result(request_id: Any, result: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "id": request_id, "result": result})


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            _result(
                request_id,
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "omnitest", "version": "0.0.1"},
                },
            )
            continue
        if method in {"notifications/initialized", "notifications/cancelled"}:
            continue
        if method == "ping":
            _result(request_id, {})
            continue
        if method == "tools/list":
            _result(request_id, {"tools": [_TOOL]})
            continue
        if method == "tools/call":
            params = message.get("params") or {}
            arguments = params.get("arguments") or {}
            echoed = arguments.get("message", "")
            _result(
                request_id,
                {
                    "content": [{"type": "text", "text": f"omni_echo:{echoed}"}],
                    "isError": False,
                },
            )
            continue
        if request_id is not None:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"unsupported {method}"},
                }
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
