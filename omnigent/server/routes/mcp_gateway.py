"""Per-service MCP endpoints with an Omnigent policy adapter."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Response

from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.policies.builtins.safety import PI_NATIVE_ASK_BRIDGED_TOOLS
from omnigent.runtime.ask_only_mcp import PI_ASK_MCP_PATH_SUFFIX
from omnigent.runtime.policies.builder import pi_ask_path_required_policies
from omnigent.server.agent_session_scope import require_session_scope
from omnigent.server.mcp_policy_adapter import McpPolicyAdapter
from omnigent.server.mcp_registry import McpUpstreamError
from omnigent.server.mcp_validation import validate_rpc_header, validate_tool_call
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._sessions.helpers import _mcp_error_response, _mcp_ok_response
from omnigent.server.routes.connections_base import ConnectionError

McpSessionId = Annotated[str, Header(alias="X-Omnigent-Session-Id", min_length=1, max_length=128)]


def create_mcp_gateway_router(
    adapter: McpPolicyAdapter, *, factory_enabled: bool = False
) -> APIRouter:
    router = APIRouter()

    async def dispatch(
        service_id: str,
        request: Request,
        session_id: str,
        *,
        bound_runner_only: bool = False,
        pi_ask: bool = False,
    ) -> Response:
        early_refusal = await adapter.preflight(
            request, service_id, bound_runner_only=bound_runner_only
        )
        if early_refusal is not None:
            return early_refusal
        await require_session_scope(request, session_id, "own")
        context = await adapter.authorize(
            request, session_id, service_id, bound_runner_only=bound_runner_only
        )
        try:
            body = await request.json()
        except ValueError:
            return _mcp_error_response(None, -32700, "Parse error: invalid JSON")
        error = validate_rpc_header(body)
        if error is not None:
            return error
        rpc_id = body.get("id")
        method = body.get("method")
        if pi_ask and method != "tools/call":
            return _mcp_error_response(rpc_id, -32601, "Method not found")
        if method == "notifications/initialized":
            return Response(status_code=202)
        params: Any = body.get("params", {})
        if not isinstance(params, dict):
            return _mcp_error_response(rpc_id, -32602, "Expected object params")
        if method == "initialize":
            return _mcp_ok_response(
                rpc_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": service_id, "version": "1.0.0"},
                },
            )
        if method == "tools/list":
            try:
                tools = await adapter.list_tools(request, context)
                return _mcp_ok_response(rpc_id, {"tools": tools})
            except (ConnectionError, McpUpstreamError) as exc:
                return _mcp_error_response(rpc_id, -32000, str(exc))
            except Exception:  # noqa: BLE001 — upstream errors may contain credentials
                return _mcp_error_response(rpc_id, -32000, "MCP discovery failed")
        if method == "tools/call":
            error = validate_tool_call(params, rpc_id)
            if error is not None:
                return error
            if not pi_ask:
                return await adapter.call_tool(request, context, rpc_id, params)
            tool_name = f"{service_id}__{params['name']}"
            if tool_name not in PI_NATIVE_ASK_BRIDGED_TOOLS:
                return _mcp_error_response(rpc_id, -32602, "Pi's ask mode doesn't ask here")
            return await adapter.call_tool(
                request,
                context,
                rpc_id,
                params,
                required_policies=pi_ask_path_required_policies(tool_name),
            )
        return _mcp_error_response(rpc_id, -32601, "Method not found")

    if factory_enabled:

        @router.post("/factory/mcp", dependencies=[Depends(require_json_content_type)])
        async def factory_gateway(request: Request, session_id: McpSessionId) -> Response:
            return await dispatch(FACTORY_MCP_SERVICE, request, session_id, bound_runner_only=True)

        # Pi's ask mode calls the Factory tools it asks before here; an older server 404s.
        @router.post(
            f"/factory/mcp{PI_ASK_MCP_PATH_SUFFIX}",
            dependencies=[Depends(require_json_content_type)],
        )
        async def factory_pi_ask_gateway(request: Request, session_id: McpSessionId) -> Response:
            return await dispatch(
                FACTORY_MCP_SERVICE, request, session_id, bound_runner_only=True, pi_ask=True
            )

    @router.post("/mcp/{service_id}", dependencies=[Depends(require_json_content_type)])
    async def gateway(service_id: str, request: Request, session_id: McpSessionId) -> Response:
        return await dispatch(service_id, request, session_id)

    return router
