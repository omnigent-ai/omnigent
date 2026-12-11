"""The runner's MCP routes on a bare app, for driving ``/mcp/execute`` in process."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from fastapi import FastAPI
from mcp.types import CallToolResult

from omnigent.runner import mcp_routes
from omnigent.runner.mcp_execution_registry import McpExecutionRegistry
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.tools.mcp import McpServerConnection

SESSION = "conv_mcp"
EXECUTE = f"/v1/sessions/{SESSION}/mcp/execute"


class Harness:
    """A FastAPI app with the MCP routes and recording fakes for every collaborator."""

    def __init__(
        self,
        *,
        mcp_manager: Any = None,
        process_manager: Any = None,
        spec_resolver: object | None = None,
    ) -> None:
        self.app = FastAPI()
        self.mcp_manager = mcp_manager
        self.spec_cache: dict[str, Any] = {}
        self.resolved_spec: AgentSpec | None = None
        self.resolved_entry: Any = None
        self.resolve_error: Exception | None = None
        self.conversations: dict[str, str] = {}
        self.published: list[tuple[str, Any]] = []
        self.recovered: list[str] = []
        self.registry = McpExecutionRegistry()
        self.inboxes: dict[str, Any] = {}
        self.async_tasks: dict[str, Any] = {}
        self.agent_ids: dict[str, str] = {SESSION: "ag_1"}
        self.compaction_requests: list[str] = []

        def _request_compaction(session_id: str) -> dict[str, object]:
            self.compaction_requests.append(session_id)
            return {"queued": True}

        async def _recover(session_id: str) -> None:
            self.recovered.append(session_id)

        async def _resolve_conv(response_id: str) -> str | None:
            return self.conversations.get(response_id)

        async def _resolve_spec_or_none(session_id: str) -> AgentSpec | None:
            return self.resolved_spec

        async def _resolve_entry(session_id: str) -> Any:
            if self.resolve_error is not None:
                raise self.resolve_error
            return self.resolved_entry

        async def _runtime_cwd(session_id: str) -> Path | None:
            return Path("/tmp/runtime-cwd")

        async def _explicit_workspace(session_id: str) -> Path | None:
            return Path("/tmp/session-workspace")

        mcp_routes.register_mcp_routes(
            self.app,
            _publish_event=lambda sid, payload: self.published.append((sid, payload)),
            _recover_undrained_subagent_results=_recover,
            _resolve_conversation_id=_resolve_conv,
            _resolve_session_agent_spec_or_none=_resolve_spec_or_none,
            _resolve_session_spec_entry=_resolve_entry,
            _session_agent_ids=self.agent_ids,
            _session_async_tasks=self.async_tasks,
            _session_harness_name=lambda sid: "claude-sdk",
            _session_inboxes=self.inboxes,
            _session_runtime_cwd=_runtime_cwd,
            _session_explicit_workspace=_explicit_workspace,
            _session_spec_cache=self.spec_cache,
            filesystem_registry=None,
            mcp_execution_registry=self.registry,
            mcp_manager=mcp_manager,  # type: ignore[arg-type]
            process_manager=process_manager,  # type: ignore[arg-type]
            resource_registry=SessionResourceRegistry(),
            runner_workspace=Path("/tmp/runner-workspace"),
            server_client=httpx.AsyncClient(base_url="http://server"),
            spec_resolver=spec_resolver,  # type: ignore[arg-type]
            terminal_registry=None,
            wake_on_async_result=None,
            request_compaction=_request_compaction,
        )

    @asynccontextmanager
    async def client(self) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://runner"
        ) as client:
            yield client

    async def execute(self, body: Any) -> tuple[int, Any]:
        async with self.client() as client:
            resp = await client.post(EXECUTE, json=body)
        return resp.status_code, resp.json()


class ConnectionBackedMcpManager:
    """
    An MCP manager whose calls go through a real connection that answers ``result``.

    The connection formats results as production does, for plain calls and
    for elicitation retries alike.

    :param result: What the MCP server answers every call with.
    :param server_name: The configured server name, e.g. ``"jira"``.
    """

    def __init__(self, result: CallToolResult, server_name: str) -> None:
        self.connection = McpServerConnection(
            config=MCPServerConfig(name=server_name, url="http://mcp.example.com/mcp")
        )

        async def call_tool(*, name: str, arguments: dict[str, Any]) -> CallToolResult:
            return result

        async def send_request(request: Any, result_type: Any) -> CallToolResult:
            return result

        self.connection._session = SimpleNamespace(  # type: ignore[assignment]
            call_tool=call_tool, send_request=send_request
        )

    async def call_tool(
        self, spec: AgentSpec, tool_name: str, arguments: Any, *, session_id: str
    ) -> str:
        return await self.connection._invoke_tool(tool_name.partition("__")[2], arguments)

    def _resolve_tool_route(self, spec: AgentSpec, tool_name: str) -> tuple[Any, str]:
        return SimpleNamespace(connection=self.connection), tool_name.partition("__")[2]
