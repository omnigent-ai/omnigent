"""Catalog execution behind the existing session MCP authorization and policy path."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import Request

from omnigent.entities import Conversation
from omnigent.server.agent_session_scope import lineage_parent_id
from omnigent.server.auth import RESERVED_USER_LOCAL, local_single_user_enabled
from omnigent.server.mcp_gateway import gateway_backend
from omnigent.server.mcp_registry import McpRegistry, McpUpstreamError
from omnigent.server.routes.connections_base import ConnectionError
from omnigent.spec.types import AgentSpec, MCPServerConfig

_logger = logging.getLogger(__name__)


def registry_user(actor: dict[str, str] | None) -> str:
    user_id = (actor or {}).get("run_as")
    if user_id:
        return user_id
    if local_single_user_enabled():
        return RESERVED_USER_LOCAL
    raise ConnectionError("An authenticated user is required for registry MCP services")


#: A team project's session's refusal of a registry service.
NO_PERSONAL_SERVICES = "A team project's sessions use no personal MCP services"


async def team_session(
    request: Request, conv: Conversation, ancestry: dict[str, Conversation | None] | None = None
) -> bool:
    """Whether *conv* runs for a verified team, so it uses no person's own MCP services: by its
    watcher's recorded team first, then its nearest project. Fails closed; reuses *ancestry*."""
    from omnigent.factory.team import (
        factory_team,
        family_root,
        may_be_a_watchers,
        watcher_records_a_team,
    )

    state = request.app.state
    factory = getattr(state, "factory", None)
    if factory is None or factory.factory_team is None:
        return False
    known = dict(ancestry or {})
    if may_be_a_watchers(conv):
        # A watcher's team holds wherever its session is filed.
        root = await asyncio.to_thread(family_root, state, conv, known)
        if root is None or await asyncio.to_thread(watcher_records_a_team, state, root):
            return True
        known[root.id] = root  # read with the lineage labels filed_project needs
    project_id = conv.project_id
    if project_id is None and lineage_parent_id(conv) is not None:
        scope = state.agent_session_scope
        found, project_id = await asyncio.to_thread(
            scope.filed_project, conv.id, loaded=conv, cache=known
        )
        if not found:
            # Parents that can't be read can't show the session is personal.
            return True
    if project_id is None:
        return False
    project = await asyncio.to_thread(factory.project, project_id, refresh_gate=False)
    # A project that's gone can't show it's personal, so it fails closed.
    return project is None or await asyncio.to_thread(factory_team, factory, project) is not None


async def registry_tools(
    registry: McpRegistry,
    request: Request,
    spec: AgentSpec,
    user_id: str | None,
) -> list[dict[str, Any]]:
    tools = []
    user = registry_user({"run_as": user_id} if user_id else None)
    for config in spec.mcp_servers:
        if config.transport != "registry":
            continue
        try:
            service = registry.service(config.name, user)
            definitions = await gateway_backend(registry, request.app.state).list_tools(
                service, user
            )
            allowed = service.allowed_tool_names(config.tools)
            for tool in definitions:
                if tool.name in allowed:
                    tools.append(
                        {
                            **tool.model_dump(by_alias=True, exclude_none=True),
                            "name": f"{config.name}__{tool.name}",
                        }
                    )
        except ConnectionError:
            continue
        except Exception:  # noqa: BLE001 — SDK errors may contain upstream credentials
            _logger.warning("Registry MCP discovery failed for service %s", config.name)
    return tools


async def execute_registry_tool(
    request: Request | None,
    conv: Conversation,
    config: MCPServerConfig,
    name: str,
    arguments: dict[str, Any],
    credential_user: str | None,
    *,
    team_checked: bool = False,
    ancestry: dict[str, Conversation | None] | None = None,
    input_responses: dict[str, Any] | None = None,
    request_state: str | None = None,
    mrtr_protocol: str | None = None,
) -> dict[str, Any]:
    """Run a registry tool for *conv*. *team_checked* says the caller already found *conv*
    isn't a team project's session; *ancestry* is as for :func:`team_session`."""
    try:
        registry = getattr(request.app.state, "mcp_registry", None) if request else None
        if registry is None or request is None or conv.archived:
            raise ConnectionError("Registry MCP is unavailable for this session")
        if not team_checked and await team_session(request, conv, ancestry):
            raise ConnectionError(NO_PERSONAL_SERVICES)
        tool = name[len(config.name) + 2 :]
        if config.tools is not None and tool not in config.tools:
            raise ConnectionError("Tool is not enabled for this session")
        user = registry_user({"run_as": credential_user} if credential_user else None)
        service = registry.service(config.name, user)
        if tool not in service.tools:
            raise ConnectionError("Tool is not allowed by the MCP registry")
        backend = gateway_backend(registry, request.app.state)
        call_kwargs: dict[str, Any] = {}
        if input_responses is not None:
            call_kwargs["input_responses"] = input_responses
        if request_state is not None:
            call_kwargs["request_state"] = request_state
        if mrtr_protocol is not None:
            call_kwargs["mrtr_protocol"] = mrtr_protocol
        result = await backend.call_tool(service, user, tool, arguments, **call_kwargs)
        extras = getattr(result, "model_extra", None) or {}
        if extras.get("resultType") == "input_required":
            input_required: dict[str, Any] = {
                "inputRequests": extras.get("inputRequests") or {},
                "requestState": extras.get("requestState", ""),
            }
            protocol = getattr(result, "_mrtr_protocol", None)
            if protocol is not None:
                input_required["protocol"] = protocol
            _logger.info(
                "Registry MCP call requires input service=%s tool=%s session=%s",
                config.name,
                tool,
                conv.id,
            )
            return {"result": {"input_required": input_required}}
        output = "\n".join(
            getattr(block, "text", None) or block.model_dump_json() for block in result.content
        )
        _logger.info(
            "Registry MCP call service=%s tool=%s session=%s error=%s",
            config.name,
            tool,
            conv.id,
            result.isError,
        )
        return {"result": {"output": output}, "isError": result.isError}
    except McpUpstreamError as exc:
        _logger.warning(
            "Registry MCP call failed service=%s tool=%s session=%s failure=%s http_status=%s%s",
            config.name,
            name,
            conv.id,
            exc.kind,
            exc.status_code,
            f" rpc_code={exc.rpc_code}" if exc.rpc_code is not None else "",
        )
        return {"error": {"code": -32000, "message": str(exc)}}
    except ConnectionError as exc:
        return {"error": {"code": -32000, "message": str(exc)}}
    except Exception:  # noqa: BLE001 — do not expose upstream exception details
        _logger.warning("Registry MCP call failed service=%s session=%s", config.name, conv.id)
        return {
            "error": {
                "code": -32000,
                "message": (
                    "MCP request failed. Check the connection in Settings > MCP; "
                    "the operation was not retried."
                ),
            }
        }
