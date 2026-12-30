"""Routes for session-scoped MCP server management."""

from __future__ import annotations

import asyncio
import gzip
import io
import logging
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urlsplit

import httpx
import yaml
from fastapi import APIRouter, Request, Response, status

from omnigent.debug_logging import add_audit_attrs
from omnigent.entities import Agent
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.live_mcp_limits import (
    LIVE_MCP_LIMIT_DETAIL,
    MAX_LIVE_MCP_RESPONSE_BYTES,
    MAX_LIVE_MCP_SERVERS,
    LiveMcpInventoryTooLarge,
)
from omnigent.mcp_selection import MCP_SELECTION_PREFIX, selected_mcp_spec
from omnigent.runtime import session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    AuthProvider,
    local_single_user_enabled,
)
from omnigent.server.bundles import bundle_location, validate_agent_bundle
from omnigent.server.routes._auth_helpers import (
    can_mutate_session_agent,
    get_user_id,
    require_access,
    require_agent_owner,
)
from omnigent.server.routes._errors import session_not_found
from omnigent.server.schemas import (
    LiveMCPServerStatus,
    MCPServerSummary,
    ReconnectLiveMCPServerRequest,
    SessionAgentChangedEvent,
    SessionLiveMCPServers,
    SetLiveMCPServerEnabledRequest,
    UpsertMCPServerRequest,
    mcp_server_summary,
)
from omnigent.spec import AgentSpec, extract_safe
from omnigent.spec.types import MCPServerConfig
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.ssrf import host_is_internal

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.runner.routing import RunnerRouter

_logger = logging.getLogger(__name__)

# Above the runner's own forwarding budgets (15 s status, 60 s reconnect).
_LIVE_MCP_STATUS_TIMEOUT_S = 20.0
_LIVE_MCP_RECONNECT_TIMEOUT_S = 70.0
_HARNESS_NOT_RUNNING_MESSAGE = (
    "This session's agent isn't running yet. Send a message to start it, then try again."
)
_HARNESS_BUSY_MESSAGE = "The session's agent did not answer in time. Try again in a moment."


@dataclass(frozen=True)
class _McpLocation:
    """Where an MCP server declaration lives inside a bundle."""

    source: Literal["file", "inline"]
    path: Path
    raw: dict[str, Any]


# Registration-time SSRF / multi-tenant-RCE guard for MCP-server declarations:
# reject an http url that targets a non-public host, and stdio transport on a
# multi-tenant server, before the declaration is persisted. Host classification
# is shared (omnigent.util.ssrf) with the connect-time redirect guard in
# omnigent.tools.mcp, so both enforcement points agree on what "internal" means.


def assert_mcp_server_request_safe(body: UpsertMCPServerRequest) -> None:
    """
    Reject an MCP-server declaration that enables SSRF or multi-tenant RCE.

    - ``http``: the url must not target a non-public address (SSRF to cloud
      metadata / internal services).
    - ``stdio``: forbidden on a multi-tenant server, where the command would be
      spawned on shared runner infrastructure with access to other tenants'
      runner environment (RCE). A single-user/local server still allows it.

    :param body: The create/update request body.
    :raises OmnigentError: ``FORBIDDEN`` when the declaration is not permitted.
    """
    if body.transport == "stdio":
        if not local_single_user_enabled():
            raise OmnigentError(
                "stdio MCP servers are not permitted on this server; use an http transport.",
                code=ErrorCode.FORBIDDEN,
            )
        return
    if body.transport == "registry":
        return
    if body.transport == "http" and body.url:
        # A single-user / local server has no other tenant to protect and is
        # expected to reach its own loopback services, so it may target internal
        # endpoints — mirroring the stdio carve-out above.
        if local_single_user_enabled():
            return
        try:
            host = urlsplit(body.url).hostname
        except ValueError:
            # Malformed authority (e.g. an unclosed IPv6 literal `http://[::1`).
            host = None
        if not host or host_is_internal(host):
            raise OmnigentError(
                "MCP server url must be a public http(s) endpoint; loopback, "
                "private, shared, link-local and cloud-metadata addresses are "
                "not allowed.",
                code=ErrorCode.FORBIDDEN,
            )


def create_session_mcp_servers_router(
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    artifact_store: ArtifactStore | None,
    agent_cache: AgentCache | None,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build routes under ``/sessions/{session_id}/agent/mcp-servers``."""

    router = APIRouter()

    async def _bound_agent(
        request: Request,
        session_id: str,
        required_level: int,
    ) -> Agent:
        """Authorize the caller and return the session's bound agent."""
        user_id = get_user_id(request, auth_provider)
        await require_access(
            user_id,
            session_id,
            required_level,
            permission_store,
            conversation_store,
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise session_not_found()
        if conv.agent_id is None:
            raise OmnigentError("Session has no agent binding", code=ErrorCode.INVALID_INPUT)
        agent = await asyncio.to_thread(agent_store.get, conv.agent_id)
        if agent is None:
            raise OmnigentError("Agent not found", code=ErrorCode.NOT_FOUND)
        return agent

    @router.get("/sessions/{session_id}/agent/mcp-servers")
    async def list_mcp_servers(request: Request, session_id: str) -> dict[str, Any]:
        """List safe MCP server summaries for a session's bound agent."""
        agent = await _bound_agent(request, session_id, LEVEL_READ)
        if agent_cache is None:
            raise OmnigentError("Agent cache not configured", code=ErrorCode.INTERNAL_ERROR)
        loaded = await asyncio.to_thread(
            agent_cache.load,
            agent.id,
            agent.bundle_location,
            expand_env=agent.operator_authored,
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        assert conv is not None
        # READ is enough to list servers, but full endpoints and args carry the
        # author's credentials: only a caller who may edit this agent sees them.
        reveal_endpoint = not agent.operator_authored and await asyncio.to_thread(
            can_mutate_session_agent,
            get_user_id(request, auth_provider),
            session_id,
            agent,
            permission_store,
            conversation_store,
            conversation=conv,
        )
        return {
            "object": "list",
            "data": [
                _summary_from_config(server, reveal_endpoint=reveal_endpoint).model_dump()
                for server in selected_mcp_spec(loaded.spec, conv.labels).mcp_servers
            ],
        }

    async def _authorize(
        request: Request, session_id: str, required_level: int, *, read_conversation: bool = False
    ) -> Conversation | None:
        user_id = get_user_id(request, auth_provider)
        return await require_access(
            user_id,
            session_id,
            required_level,
            permission_store,
            conversation_store,
            read_conversation=read_conversation,
        )

    @router.get("/sessions/{session_id}/live-mcp-servers")
    async def get_live_mcp_servers(request: Request, session_id: str) -> SessionLiveMCPServers:
        """Report the MCP connections the session's running harness holds.

        Never starts a harness; a session whose harness has not started yet
        answers ``live: false`` with ``reason: "not_running"``.
        """
        await _authorize(request, session_id, LEVEL_READ)
        try:
            response = await _live_mcp_runner_request(
                runner_router,
                session_id,
                "GET",
                "live-mcp-servers",
                timeout=_LIVE_MCP_STATUS_TIMEOUT_S,
            )
        except OmnigentError as exc:
            if exc.code == ErrorCode.WRONG_REPLICA:
                raise  # The client re-addresses the request to the runner's replica.
            return SessionLiveMCPServers(live=False, reason="unavailable", detail=exc.message)
        except httpx.TimeoutException:
            return SessionLiveMCPServers(
                live=False, reason="unavailable", detail=_HARNESS_BUSY_MESSAGE
            )
        # A closed host tunnel raises the built-in ConnectionError, not an httpx error.
        except (httpx.HTTPError, ConnectionError):
            _logger.warning(
                "live MCP status read failed for session=%s", session_id, exc_info=True
            )
            return SessionLiveMCPServers(
                live=False, reason="unavailable", detail="Could not reach the session's host."
            )
        if response is None:
            return SessionLiveMCPServers(live=False, reason="not_running")
        payload = _runner_error_payload(response)
        try:
            agent_servers = _live_mcp_entries(payload.get("agent_servers"))
        except LiveMcpInventoryTooLarge:
            return SessionLiveMCPServers(
                live=False, reason="unavailable", detail=LIVE_MCP_LIMIT_DETAIL
            )
        if response.status_code == status.HTTP_404_NOT_FOUND:
            # The harness cannot report MCP status, or the runner predates this route.
            return SessionLiveMCPServers(
                live=False, reason="unsupported", agent_servers=agent_servers
            )
        if response.status_code == status.HTTP_504_GATEWAY_TIMEOUT:
            return SessionLiveMCPServers(
                live=False,
                reason="unavailable",
                detail=_HARNESS_BUSY_MESSAGE,
                agent_servers=agent_servers,
            )
        if response.is_error:
            return SessionLiveMCPServers(
                live=False,
                reason="unavailable",
                detail=_runner_error_detail(response) or "The session's agent could not report.",
                agent_servers=agent_servers,
            )
        try:
            return _live_mcp_servers_from_runner(payload)
        except LiveMcpInventoryTooLarge:
            return SessionLiveMCPServers(
                live=False, reason="unavailable", detail=LIVE_MCP_LIMIT_DETAIL
            )

    @router.post("/sessions/{session_id}/live-mcp-servers/reconnect")
    async def reconnect_live_mcp_server(
        request: Request,
        session_id: str,
        body: ReconnectLiveMCPServerRequest,
    ) -> SessionLiveMCPServers:
        """Reconnect one MCP server in the session's running harness.

        A refused reconnect still answers 200, with the harness's reason in
        ``reconnect_error`` and the connections as they stand.
        """
        await _authorize(request, session_id, LEVEL_EDIT)
        add_audit_attrs(server_name=body.name)
        return await _live_mcp_action(
            runner_router,
            session_id,
            "live-mcp-servers/reconnect",
            {"name": body.name},
            server_name=body.name,
            unsupported="This session's agent can't reconnect MCP servers.",
            failed="The session's agent could not reconnect.",
        )

    @router.post("/sessions/{session_id}/live-mcp-servers/enabled")
    async def set_live_mcp_server_enabled(
        request: Request,
        session_id: str,
        body: SetLiveMCPServerEnabledRequest,
    ) -> SessionLiveMCPServers:
        """Enable or disable one MCP server in the session's running harness.

        claude-native runs Claude Code's own ``/mcp enable|disable``, which saves
        the choice for the session's project folder.
        """
        conversation = await _authorize(request, session_id, LEVEL_EDIT, read_conversation=True)
        add_audit_attrs(server_name=body.name)
        return await _live_mcp_action(
            runner_router,
            session_id,
            "live-mcp-servers/enabled",
            {"name": body.name, "enabled": body.enabled},
            conversation=conversation if conversation and conversation.id == session_id else None,
            server_name=body.name,
            unsupported="This session's agent can't enable or disable MCP servers.",
            failed=f"The session's agent could not {'enable' if body.enabled else 'disable'} it.",
        )

    @router.post("/sessions/{session_id}/agent/mcp-servers")
    async def create_mcp_server(
        request: Request,
        session_id: str,
        body: UpsertMCPServerRequest,
    ) -> MCPServerSummary:
        """Create one MCP server declaration on a session-scoped agent."""
        if body.transport == "registry":
            return await _select_registry(request, session_id, body, mode="create")
        agent, user_id = await _editable_agent(request, session_id)
        await asyncio.to_thread(assert_mcp_server_request_safe, body)
        spec = await asyncio.to_thread(
            _mutate_bundle,
            agent,
            body,
            session_id=session_id,
            mode="create",
            target_name=None,
            created_by=user_id,
        )
        await _reset_runner_session_agent_cache(session_id, agent.id, runner_router)
        _publish_agent_changed(session_id, agent)
        add_audit_attrs(server_name=body.name)
        return _summary_from_spec(spec, body.name, reveal_endpoint=True)

    @router.put("/sessions/{session_id}/agent/mcp-servers/{server_name}")
    async def update_mcp_server(
        request: Request,
        session_id: str,
        server_name: str,
        body: UpsertMCPServerRequest,
    ) -> MCPServerSummary:
        """Replace one MCP server declaration on a session-scoped agent."""
        if body.transport == "registry":
            return await _select_registry(
                request, session_id, body, mode="update", target_name=server_name
            )
        agent, user_id = await _editable_agent(request, session_id)
        await asyncio.to_thread(assert_mcp_server_request_safe, body)
        spec = await asyncio.to_thread(
            _mutate_bundle,
            agent,
            body,
            session_id=session_id,
            mode="update",
            target_name=server_name,
            created_by=user_id,
        )
        await _reset_runner_session_agent_cache(session_id, agent.id, runner_router)
        _publish_agent_changed(session_id, agent)
        add_audit_attrs(server_name=server_name)
        return _summary_from_spec(spec, body.name, reveal_endpoint=True)

    @router.delete(
        "/sessions/{session_id}/agent/mcp-servers/{server_name}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def delete_mcp_server(
        request: Request,
        session_id: str,
        server_name: str,
    ) -> Response:
        """Delete one MCP server declaration from a session-scoped agent."""
        agent = await _bound_agent(request, session_id, LEVEL_OWNER)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise session_not_found()
        selected = conv.labels.get(MCP_SELECTION_PREFIX + server_name) == "1"
        if not selected:
            spec = await _selection_spec(session_id, agent)
            selected = any(
                s.name == server_name and s.transport == "registry" for s in spec.mcp_servers
            )
        if selected:
            if conv.sub_agent_name:
                raise OmnigentError(
                    "Named sub-agents use their authored MCP services",
                    code=ErrorCode.INVALID_INPUT,
                )
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {MCP_SELECTION_PREFIX + server_name: "0"},
            )
            await _reset_runner_session_agent_cache(session_id, agent.id, runner_router)
            _publish_agent_changed(session_id, agent)
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        agent, user_id = await _editable_agent(request, session_id)
        await asyncio.to_thread(
            _mutate_bundle,
            agent,
            None,
            session_id=session_id,
            mode="delete",
            target_name=server_name,
            created_by=user_id,
        )
        await _reset_runner_session_agent_cache(session_id, agent.id, runner_router)
        _publish_agent_changed(session_id, agent)
        add_audit_attrs(server_name=server_name)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    async def _selection_spec(session_id: str, agent: Agent) -> AgentSpec:
        if agent_cache is None:
            raise OmnigentError("Agent cache not configured", code=ErrorCode.INTERNAL_ERROR)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise session_not_found()
        loaded = await asyncio.to_thread(
            agent_cache.load, agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        return selected_mcp_spec(loaded.spec, conv.labels)

    async def _select_registry(
        request: Request,
        session_id: str,
        body: UpsertMCPServerRequest,
        *,
        mode: str,
        target_name: str | None = None,
    ) -> MCPServerSummary:
        agent = await _bound_agent(request, session_id, LEVEL_OWNER)
        user_id = get_user_id(request, auth_provider)
        _require_registry_service(request, body.name, user_id)
        await _require_registry_runtime(request, session_id, body.name)
        spec = await _selection_spec(session_id, agent)
        existing = {server.name: server for server in spec.mcp_servers}
        if mode == "create" and body.name in existing:
            raise OmnigentError(
                f"MCP server {body.name!r} already exists", code=ErrorCode.CONFLICT
            )
        if mode == "update":
            assert target_name is not None
            target = existing.get(target_name)
            if target is None:
                raise OmnigentError("MCP server not found", code=ErrorCode.NOT_FOUND)
            if target.transport != "registry" or target_name != body.name:
                raise OmnigentError(
                    "Remove the existing MCP service before selecting another",
                    code=ErrorCode.INVALID_INPUT,
                )
        # A service selection cannot change authored tool restrictions.
        updates = {MCP_SELECTION_PREFIX + body.name: "1"}
        next_spec = selected_mcp_spec(spec, updates)
        await asyncio.to_thread(conversation_store.set_labels, session_id, updates)
        await _reset_runner_session_agent_cache(session_id, agent.id, runner_router)
        _publish_agent_changed(session_id, agent)
        add_audit_attrs(server_name=body.name)
        return _summary_from_spec(
            next_spec,
            body.name,
            reveal_endpoint=agent.session_id is not None and not agent.operator_authored,
        )

    async def _require_registry_runtime(request: Request, session_id: str, service: str) -> None:
        from omnigent.runner.routing import routing_host_id
        from omnigent.server.runtime_compatibility import require_runtime_support

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise session_not_found()
        if conv.sub_agent_name:
            raise OmnigentError(
                "Named sub-agents use their authored MCP services",
                code=ErrorCode.INVALID_INPUT,
            )
        routed_host_id = await asyncio.to_thread(routing_host_id, conv, conversation_store)
        # The wrong-replica check reads the host store; keep it off the event loop.
        await asyncio.to_thread(
            require_runtime_support,
            [service],
            host_id=routed_host_id,
            runner_id=conv.runner_id,
            host_registry=getattr(request.app.state, "host_registry", None),
            tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            runner_router=runner_router,
        )

    async def _editable_agent(request: Request, session_id: str) -> tuple[Agent, str | None]:
        """Authorize the owner and return an editable session-scoped agent.

        Returns the agent together with the authenticated caller id, which
        the mutation persists as the agent's owner (claim-on-write) for
        legacy rows that predate the ``created_by`` column.
        """
        agent = await _bound_agent(request, session_id, LEVEL_OWNER)
        if agent.session_id is None:
            raise OmnigentError(
                "Built-in agents are read-only through this endpoint.",
                code=ErrorCode.INVALID_INPUT,
            )
        # A session-scoped agent row can be bound into several sessions, so
        # editing it through a session that does not own the row needs EDIT on
        # the owning session; READ there must not be enough to rewrite another
        # user's private agent.
        if agent.session_id != session_id:
            await require_access(
                get_user_id(request, auth_provider),
                agent.session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
            )
        if artifact_store is None or agent_cache is None:
            raise OmnigentError(
                "Agent bundle storage not configured",
                code=ErrorCode.INTERNAL_ERROR,
            )
        # Owner-only: an MCP-server edit rewrites the agent bundle (a new
        # server injects an arbitrary spawn command), so a LEVEL_EDIT grant
        # on the session is not enough — only the creating user or an admin
        # may edit it.
        user_id = get_user_id(request, auth_provider)
        await asyncio.to_thread(require_agent_owner, user_id, agent, permission_store)
        return agent, user_id

    def _mutate_bundle(
        agent: Agent,
        body: UpsertMCPServerRequest | None,
        *,
        session_id: str,
        mode: Literal["create", "update", "delete"],
        target_name: str | None,
        created_by: str | None = None,
    ) -> AgentSpec:
        """Edit the bundle, validate it, store it, and refresh cache."""
        assert artifact_store is not None
        assert agent_cache is not None
        conv = conversation_store.get_conversation(session_id)
        if conv is None:
            raise session_not_found()

        bundle_bytes = artifact_store.get(agent.bundle_location)
        if bundle_bytes is None:
            raise OmnigentError("Agent bundle not found", code=ErrorCode.INTERNAL_ERROR)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "agent"
            extract_safe(bundle_bytes, root)

            current_spec = validate_agent_bundle(
                bundle_bytes,
                enforce_handler_allowlist=True,
            )
            current_names = {server.name for server in current_spec.mcp_servers} | {
                server.name for server in selected_mcp_spec(current_spec, conv.labels).mcp_servers
            }
            if mode == "create":
                assert body is not None
                if body.name in current_names:
                    raise OmnigentError(
                        f"MCP server {body.name!r} already exists",
                        code=ErrorCode.CONFLICT,
                    )
                _write_new_mcp_server(root, body)
            elif mode == "update":
                assert body is not None
                assert target_name is not None
                location = _find_mcp_location(root, target_name)
                if location is None:
                    raise OmnigentError("MCP server not found", code=ErrorCode.NOT_FOUND)
                if body.name != target_name and body.name in current_names:
                    raise OmnigentError(
                        f"MCP server {body.name!r} already exists",
                        code=ErrorCode.CONFLICT,
                    )
                _replace_mcp_server(location, target_name, body)
            else:
                assert target_name is not None
                location = _find_mcp_location(root, target_name)
                if location is None:
                    raise OmnigentError("MCP server not found", code=ErrorCode.NOT_FOUND)
                _delete_mcp_server(location, target_name)

            new_bundle = _tar_gz_dir(root, original_bundle=bundle_bytes)
            new_spec = validate_agent_bundle(
                new_bundle,
                enforce_handler_allowlist=True,
            )
            if new_spec.name != agent.name:
                raise OmnigentError(
                    "MCP edit changed the agent name; refusing to save.",
                    code=ErrorCode.INVALID_INPUT,
                )
            new_spec = selected_mcp_spec(new_spec, conv.labels)

        new_location = bundle_location(agent.id, new_bundle)
        # Sha-segment compare: legacy rows keep an ``ag_``-prefixed left
        # segment (physical artifact key); only the sha encodes content.
        if new_location.rsplit("/", 1)[-1] != agent.bundle_location.rsplit("/", 1)[-1]:
            artifact_store.put(new_location, new_bundle)
            if agent_store.supports_config_edit:
                updated = agent_store.update_configuration(
                    agent, new_location, description=agent.description, created_by=created_by
                )
                if updated is None:
                    raise OmnigentError(
                        "Agent changed during MCP edit; reload before saving",
                        code=ErrorCode.CONFLICT,
                    )
            else:
                updated = agent_store.update(agent.id, new_location, created_by)
            if updated is None:
                raise OmnigentError("Agent not found", code=ErrorCode.NOT_FOUND)
            agent_cache.replace(
                agent.id,
                new_location,
                new_bundle,
                expand_env=agent.operator_authored,
            )
        return new_spec

    return router


async def _reset_runner_session_agent_cache(
    session_id: str,
    agent_id: str,
    runner_router: RunnerRouter | None,
) -> None:
    """Ask the bound runner to forget cached spec/tool data for this session."""
    if runner_router is None:
        return
    try:
        routed = await asyncio.to_thread(runner_router.client_for_session_control, session_id)
    except (LookupError, httpx.HTTPError, OmnigentError):
        # The session may not be runner-bound yet. Persisting the bundle is
        # still correct; the next runner bind resolves the updated spec.
        return

    try:
        resp = await routed.client.post(
            f"/v1/sessions/{quote(session_id, safe='')}/agent-cache/reset",
            json={"agent_id": agent_id},
            timeout=15.0,
        )
        resp.raise_for_status()
    except (ConnectionError, RuntimeError, httpx.HTTPError):
        _logger.warning(
            "runner agent-cache reset failed after MCP edit for session=%s agent=%s",
            session_id,
            agent_id,
            exc_info=True,
        )


async def _live_mcp_runner_request(
    runner_router: RunnerRouter | None,
    session_id: str,
    method: Literal["GET", "POST"],
    path: str,
    *,
    timeout: float,
    json: dict[str, Any] | None = None,
    conversation: Conversation | None = None,
) -> httpx.Response | None:
    """Send a live-MCP request to the session's runner; ``None`` when no runner holds it.

    :raises OmnigentError: The session's runner is offline.
    """
    if runner_router is None:
        return None
    routed = await asyncio.to_thread(
        runner_router.client_for_existing_conversation, session_id, conversation=conversation
    )
    if routed is None:
        return None
    response = await routed.client.request(
        method,
        f"/v1/sessions/{quote(session_id, safe='')}/{path}",
        json=json,
        timeout=timeout,
    )
    declared = response.headers.get("content-length")
    try:
        too_large = declared is not None and int(declared) > MAX_LIVE_MCP_RESPONSE_BYTES
    except ValueError:
        too_large = True
    if too_large or len(response.content) > MAX_LIVE_MCP_RESPONSE_BYTES:
        raise OmnigentError(LIVE_MCP_LIMIT_DETAIL, code=ErrorCode.RUNNER_UNAVAILABLE)
    return response


def _runner_error_payload(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _runner_error_code(response: httpx.Response) -> str | None:
    code = _runner_error_payload(response).get("error")
    return code if isinstance(code, str) else None


def _runner_error_detail(response: httpx.Response) -> str | None:
    detail = _runner_error_payload(response).get("detail")
    return detail if isinstance(detail, str) and detail.strip() else None


async def _live_mcp_action(
    runner_router: RunnerRouter | None,
    session_id: str,
    path: str,
    payload: dict[str, Any],
    *,
    server_name: str,
    unsupported: str,
    failed: str,
    conversation: Conversation | None = None,
) -> SessionLiveMCPServers:
    """Send one live-MCP control to the session's runner and translate its answer.

    :raises OmnigentError: The harness is not running or busy, has no such
        server, cannot do this, or did not answer.
    """
    try:
        response = await _live_mcp_runner_request(
            runner_router,
            session_id,
            "POST",
            path,
            json=payload,
            timeout=_LIVE_MCP_RECONNECT_TIMEOUT_S,
            conversation=conversation,
        )
    except httpx.TimeoutException as exc:
        raise OmnigentError(_HARNESS_BUSY_MESSAGE, code=ErrorCode.RUNNER_UNAVAILABLE) from exc
    except (httpx.HTTPError, ConnectionError) as exc:
        raise OmnigentError(
            "Could not reach the session's host.", code=ErrorCode.RUNNER_UNAVAILABLE
        ) from exc
    if (
        response is not None
        and response.status_code == status.HTTP_409_CONFLICT
        and _runner_error_code(response) == "harness_busy"
    ):
        raise OmnigentError(
            _runner_error_detail(response) or "The session's agent is busy. Try again soon.",
            code=ErrorCode.CONFLICT,
        )
    if response is None or response.status_code == status.HTTP_409_CONFLICT:
        raise OmnigentError(_HARNESS_NOT_RUNNING_MESSAGE, code=ErrorCode.CONFLICT)
    if response.status_code == status.HTTP_404_NOT_FOUND:
        if _runner_error_code(response) == "mcp_server_unknown":
            raise OmnigentError(
                f"This session's agent has no MCP server named {server_name!r}.",
                code=ErrorCode.NOT_FOUND,
            )
        raise OmnigentError(unsupported, code=ErrorCode.NOT_FOUND)
    if response.status_code == status.HTTP_504_GATEWAY_TIMEOUT:
        raise OmnigentError(_HARNESS_BUSY_MESSAGE, code=ErrorCode.RUNNER_UNAVAILABLE)
    if response.is_error:
        raise OmnigentError(
            _runner_error_detail(response) or failed, code=ErrorCode.RUNNER_UNAVAILABLE
        )
    try:
        return _live_mcp_servers_from_runner(_runner_error_payload(response))
    except LiveMcpInventoryTooLarge as exc:
        raise OmnigentError(LIVE_MCP_LIMIT_DETAIL, code=ErrorCode.RUNNER_UNAVAILABLE) from exc


def _live_mcp_servers_from_runner(payload: dict[str, Any]) -> SessionLiveMCPServers:
    """Translate the runner's ``{running, servers, agent_servers?, reconnect_error?, ...}``."""
    reconnect_error = payload.get("reconnect_error")
    reconnect_error = reconnect_error if isinstance(reconnect_error, str) else None
    agent_servers = _live_mcp_entries(payload.get("agent_servers"))
    if payload.get("running") is not True:
        return SessionLiveMCPServers(
            live=False,
            reason="not_running",
            agent_servers=agent_servers,
            reconnect_error=reconnect_error,
        )
    if payload.get("status_unavailable") is True:
        return SessionLiveMCPServers(
            live=False,
            reason="unavailable",
            detail="The session's agent could not report its MCP connections.",
            agent_servers=agent_servers,
            reconnect_error=reconnect_error,
        )
    return SessionLiveMCPServers(
        live=True,
        servers=_live_mcp_entries(payload.get("servers")),
        agent_servers=agent_servers,
        partial=payload.get("partial") is True,
        can_toggle=payload.get("can_toggle") is True,
        reconnect_error=reconnect_error,
    )


def _live_mcp_entries(entries: object) -> list[LiveMCPServerStatus]:
    """Validate a runner's live MCP entries, skipping malformed ones.

    :raises LiveMcpInventoryTooLarge: When there are more entries than a live answer may carry.
    """
    if not isinstance(entries, list):
        return []
    if len(entries) > MAX_LIVE_MCP_SERVERS:
        raise LiveMcpInventoryTooLarge()
    servers: list[LiveMCPServerStatus] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            servers.append(LiveMCPServerStatus.model_validate(entry))
        except ValueError:
            _logger.debug("skipping malformed live MCP entry %r", entry)
    return servers


def _publish_agent_changed(session_id: str, agent: Agent) -> None:
    """Tell connected clients to refetch the session agent object."""
    event = SessionAgentChangedEvent(
        type="session.agent_changed",
        conversation_id=session_id,
        agent_id=agent.id,
        agent_name=agent.name,
    )
    session_stream.publish(session_id, event.model_dump())


def _summary_from_config(server: MCPServerConfig, *, reveal_endpoint: bool) -> MCPServerSummary:
    """Return the safe API summary for an MCP server config."""
    return mcp_server_summary(server, reveal_endpoint=reveal_endpoint)


def _summary_from_spec(spec: AgentSpec, name: str, *, reveal_endpoint: bool) -> MCPServerSummary:
    """Find a saved server in a parsed spec and return its summary."""
    for server in spec.mcp_servers:
        if server.name == name:
            return _summary_from_config(server, reveal_endpoint=reveal_endpoint)
    raise OmnigentError("MCP server was not saved", code=ErrorCode.INTERNAL_ERROR)


def _require_registry_service(request: Request, service_id: str, user_id: str | None) -> None:
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes.connections_base import ConnectionError

    registry = getattr(request.app.state, "mcp_registry", None)
    try:
        if registry is None:
            raise ConnectionError("MCP registry is not configured")
        registry.service(service_id, user_id or RESERVED_USER_LOCAL)
    except ConnectionError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.FORBIDDEN) from exc


def _write_new_mcp_server(root: Path, body: UpsertMCPServerRequest) -> None:
    """Create an MCP declaration in the bundle."""
    inline_path = _single_yaml_path(root)
    if inline_path is not None:
        _write_inline_server(inline_path, None, body, existing={})
        return

    mcp_dir = root / "tools" / "mcp"
    mcp_dir.mkdir(parents=True, exist_ok=True)
    path = mcp_dir / f"{body.name}.yaml"
    path.write_text(yaml.safe_dump(_body_to_file_yaml(body, {}), sort_keys=False))


def _replace_mcp_server(
    location: _McpLocation,
    target_name: str,
    body: UpsertMCPServerRequest,
) -> None:
    """Replace an existing MCP declaration."""
    if location.source == "file":
        next_path = location.path.with_name(f"{body.name}.yaml")
        next_path.write_text(
            yaml.safe_dump(_body_to_file_yaml(body, location.raw), sort_keys=False)
        )
        if next_path != location.path:
            location.path.unlink()
        return
    _write_inline_server(location.path, target_name, body, existing=location.raw)


def _delete_mcp_server(location: _McpLocation, target_name: str) -> None:
    """Remove an MCP declaration."""
    if location.source == "file":
        location.path.unlink()
        return

    config = _read_yaml_mapping(location.path)
    tools = config.get("tools")
    if isinstance(tools, dict):
        tools.pop(target_name, None)
    location.path.write_text(yaml.safe_dump(config, sort_keys=False))


def _find_mcp_location(root: Path, name: str) -> _McpLocation | None:
    """Find a server declaration by parsed MCP server name."""
    mcp_dir = root / "tools" / "mcp"
    if mcp_dir.is_dir():
        for path in sorted(mcp_dir.glob("*.yaml")):
            raw = _read_yaml_mapping(path)
            if str(raw.get("name")) == name:
                return _McpLocation(source="file", path=path, raw=raw)

    config_path = root / "config.yaml"
    if not config_path.exists():
        config_path = _single_yaml_path(root) or config_path
    if config_path.exists():
        config = _read_yaml_mapping(config_path)
        tools = config.get("tools")
        if isinstance(tools, dict):
            inline_raw = tools.get(name)
            if isinstance(inline_raw, dict) and str(inline_raw.get("type", "")) == "mcp":
                return _McpLocation(source="inline", path=config_path, raw=dict(inline_raw))
    return None


def _single_yaml_path(root: Path) -> Path | None:
    """Return the single-file agent YAML path when the bundle has one."""
    if (root / "config.yaml").exists():
        return None
    matches = [
        path
        for path in root.iterdir()
        if path.is_file() and path.suffix.lower() in {".yaml", ".yml"}
    ]
    return matches[0] if len(matches) == 1 else None


def _write_inline_server(
    config_path: Path,
    old_name: str | None,
    body: UpsertMCPServerRequest,
    *,
    existing: dict[str, Any],
) -> None:
    """Write or move an inline ``tools.<name>.type: mcp`` block."""
    config = _read_yaml_mapping(config_path)
    tools = config.get("tools")
    if not isinstance(tools, dict):
        tools = {}
        config["tools"] = tools
    if old_name is not None and old_name != body.name:
        tools.pop(old_name, None)
    tools[body.name] = _body_to_inline_yaml(body, existing)
    config_path.write_text(yaml.safe_dump(config, sort_keys=False))


def _body_to_file_yaml(
    body: UpsertMCPServerRequest,
    existing: dict[str, Any],
) -> dict[str, Any]:
    """Serialize a request body as ``tools/mcp/<name>.yaml``."""
    result: dict[str, Any] = {"name": body.name, "transport": body.transport}
    _copy_description(result, body)
    if body.transport == "http":
        result["url"] = body.url
        _apply_headers(result, body, existing)
        _preserve_keys(result, existing, ("auth", "timeout", "retry"))
    else:
        result["command"] = body.command
        if body.args:
            result["args"] = body.args
        _preserve_keys(result, existing, ("env", "timeout", "retry"))
    return result


def _body_to_inline_yaml(
    body: UpsertMCPServerRequest,
    existing: dict[str, Any],
) -> dict[str, Any]:
    """Serialize a request body as an inline ``tools`` MCP block."""
    result: dict[str, Any] = {"type": "mcp"}
    _copy_description(result, body)
    if body.transport == "http":
        result["url"] = body.url
        _apply_headers(result, body, existing)
        _preserve_keys(result, existing, ("auth", "timeout", "retry"))
    else:
        result["command"] = body.command
        if body.args:
            result["args"] = body.args
        _preserve_keys(result, existing, ("env", "timeout", "retry"))
    return result


_REDACTED_SENTINEL = "[REDACTED]"


def _apply_headers(
    result: dict[str, Any],
    body: UpsertMCPServerRequest,
    existing: dict[str, Any],
) -> None:
    """Write headers into the YAML result.

    Uses body.headers when provided; falls back to preserving the existing
    bundle's headers so a URL-only edit doesn't wipe configured auth tokens.
    Omits the key entirely when neither is present.

    Values equal to ``"[REDACTED]"`` are treated as the UI's sentinel for
    "this header exists but I didn't change it" — those values are restored
    from the existing bundle rather than written as the literal string.
    """
    if body.headers is not None:
        if not body.headers:
            # Explicitly cleared — omit the key entirely.
            return
        existing_headers: dict[str, Any] = existing.get("headers") or {}
        merged = {
            k: (existing_headers.get(k, v) if v == _REDACTED_SENTINEL else v)
            for k, v in body.headers.items()
        }
        result["headers"] = merged
    elif "headers" in existing:
        result["headers"] = existing["headers"]


def _copy_description(result: dict[str, Any], body: UpsertMCPServerRequest) -> None:
    """Copy a non-empty description into a YAML mapping."""
    if body.description:
        result["description"] = body.description


def _preserve_keys(
    result: dict[str, Any],
    existing: dict[str, Any],
    keys: tuple[str, ...],
) -> None:
    """Preserve hidden or advanced config keys from the existing YAML."""
    for key in keys:
        if key in existing:
            result[key] = existing[key]


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    """Read a YAML mapping from disk."""
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        raise OmnigentError(
            f"YAML file must be a mapping: {path.name}",
            code=ErrorCode.INVALID_INPUT,
        )
    return raw


def _normalize_tarinfo(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo:
    """Make tar members deterministic before content-addressing."""
    tarinfo.mtime = 0
    tarinfo.uid = 0
    tarinfo.gid = 0
    tarinfo.uname = ""
    tarinfo.gname = ""
    tarinfo.mode = 0o755 if tarinfo.isdir() or tarinfo.mode & 0o111 else 0o644
    return tarinfo


def _tar_gz_dir(bundle_dir: Path, *, original_bundle: bytes | None = None) -> bytes:
    """Pack a bundle directory into deterministic ``.tar.gz`` bytes."""
    # extract_safe drops attributes; restore only executable bits from the validated archive.
    if original_bundle is not None:
        with tarfile.open(fileobj=io.BytesIO(original_bundle), mode="r:*") as archive:
            for member in archive:
                path = bundle_dir / member.name
                if member.isfile() and path.is_file():
                    path.chmod(0o644 | (member.mode & 0o111))
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        tf.add(str(bundle_dir), arcname=".", filter=_normalize_tarinfo)
    return buf.getvalue()
