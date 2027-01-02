"""Apply Omnigent session authorization and policies around any MCP backend."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi import HTTPException, Request, Response

from omnigent.entities import Conversation, Project
from omnigent.entities.conversation import MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.mcp_gateway import gateway_backend
from omnigent.server.mcp_identity import mcp_policy_actor, runner_authorized
from omnigent.server.mcp_registry import McpRegistry, McpService
from omnigent.server.mcp_validation import validate_rpc_header, validate_tool_call
from omnigent.server.permissions import check_session_access
from omnigent.server.registry_gateway import (
    NO_PERSONAL_SERVICES,
    execute_registry_tool,
    registry_user,
    team_session,
)
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes._sessions.common import (
    _session_active_response_cache,
    _session_response_opener_cache,
)
from omnigent.server.routes._sessions.helpers import (
    _build_actor,
    _load_agent_spec_for_session,
    _mcp_error_response,
    _mcp_ok_response,
)
from omnigent.server.routes._sessions.orchestration import _handle_mcp_tools_call
from omnigent.server.routes.connections_base import ConnectionError
from omnigent.spec.types import MCPServerConfig
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.permission_store import PermissionStore


@dataclass(frozen=True)
class McpPolicyContext:
    conversation: Conversation
    config: MCPServerConfig
    #: Registry service for remote execution; ``None`` for server-run Factory tools.
    service: McpService | None
    credential_user: str
    policy_actor: dict[str, str] | None
    #: Return this refusal without running the tool or its policies.
    tool_error: str | None = None
    forwarded_cap: bool = False
    #: Caller whose Edit access was approved by authorize for this request.
    authorized_caller: str | None = None
    ancestry: dict[str, Conversation | None] = field(default_factory=dict)
    #: Project loaded while authorizing this Factory request.
    factory_project: Project | None = None
    #: Authorize found the session isn't a team project's, so its call needn't ask again.
    team_checked: bool = False


class McpPolicyAdapter:
    """Keep session state and approval handling outside the execution backend."""

    def __init__(
        self,
        conversation_store: ConversationStore,
        agent_store: AgentStore,
        auth_provider: AuthProvider | None,
        permission_store: PermissionStore | None,
    ) -> None:
        self.conversation_store = conversation_store
        self.agent_store = agent_store
        self.auth_provider = auth_provider
        self.permission_store = permission_store

    async def preflight(
        self, request: Request, service_id: str, *, bound_runner_only: bool = False
    ) -> Response | None:
        """Check Factory's gate, deferring target reads when a bound runner is required."""
        if service_id != FACTORY_MCP_SERVICE:
            return None
        factory = getattr(request.app.state, "factory", None)
        if factory is None:
            return None
        require_user(request, self.auth_provider)
        tool_error = await factory.preflight_tool_request(request, gate_only=bound_runner_only)
        if tool_error is None and not bound_runner_only:
            return None
        try:
            body = await request.json()
        except ValueError:
            return _mcp_error_response(None, -32700, "Parse error: invalid JSON")
        error = validate_rpc_header(body)
        if error is not None:
            return error
        rpc_id = body.get("id")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return _mcp_error_response(rpc_id, -32602, "Expected object params")
        if bound_runner_only and body.get("method") != "tools/call":
            return None
        error = validate_tool_call(params, rpc_id)
        if error is not None:
            return error
        if bound_runner_only:
            from omnigent.factory.tools import parse_tool_arguments

            try:
                parse_tool_arguments(params["name"], params.get("arguments", {}))
            except OmnigentError as exc:
                tool_error = exc.message
        if tool_error is None:
            return None
        return _mcp_ok_response(
            rpc_id,
            {"content": [{"type": "text", "text": tool_error}], "isError": True},
        )

    async def authorize(
        self,
        request: Request,
        session_id: str,
        service_id: str,
        *,
        bound_runner_only: bool = False,
    ) -> McpPolicyContext:
        caller = require_user(request, self.auth_provider)
        ancestry: dict[str, Conversation | None] = {}
        await require_access(
            caller,
            session_id,
            LEVEL_EDIT,
            self.permission_store,
            self.conversation_store,
            ancestry=ancestry,
        )
        conv = ancestry.get(session_id)
        if conv is None:
            conv = await asyncio.to_thread(self.conversation_store.get_conversation, session_id)
        if conv is None or conv.archived:
            raise HTTPException(404, "MCP session is unavailable")
        if service_id == FACTORY_MCP_SERVICE:
            context = await self._authorize_factory(
                request, conv, caller, bound_runner_only=bound_runner_only, ancestry=ancestry
            )
            return replace(context, authorized_caller=caller, ancestry=ancestry)
        spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, self.agent_store)
        config = (
            next(
                (
                    c
                    for c in spec.mcp_servers
                    if c.transport == "registry" and c.name == service_id
                ),
                None,
            )
            if spec
            else None
        )
        if config is None:
            raise HTTPException(403, "MCP service is not selected for this session")
        if await team_session(request, conv, ancestry):
            raise HTTPException(403, NO_PERSONAL_SERVICES)
        registry: McpRegistry | None = getattr(request.app.state, "mcp_registry", None)
        if registry is None:
            raise HTTPException(404, "MCP gateway is not configured")
        try:
            user = registry_user(_build_actor(caller))
            service = registry.service(service_id, user)
        except ConnectionError as exc:
            raise HTTPException(403, str(exc)) from None
        return McpPolicyContext(
            conv,
            config,
            service,
            user,
            mcp_policy_actor(request, conv, caller),
            authorized_caller=caller,
            ancestry=ancestry,
            team_checked=True,
        )

    async def _authorize_factory(
        self,
        request: Request,
        conv: Conversation,
        caller: str | None,
        *,
        bound_runner_only: bool = False,
        ancestry: dict[str, Conversation | None] | None = None,
    ) -> McpPolicyContext:
        """Only the session's runner may reach Factory tools, and only while its gate is open.

        Every request asks the gate again, so turning Factory off for the session's
        owner or project takes effect without a reconnect.
        """
        factory = getattr(request.app.state, "factory", None)
        if factory is None or not factory.has_tool_providers():
            raise HTTPException(404, "MCP service is unavailable")
        if not runner_authorized(request, conv, bound_only=bound_runner_only):
            raise HTTPException(403, "Factory tools require the session's runner")
        actor = mcp_policy_actor(request, conv, caller)
        tool_error = await factory.preflight_tool_request(request, conv, actor)
        forwarded_cap = False
        project = None
        if tool_error is None:
            owner = None
            lineage_cap = None
            if conv.project_id is None and conv.parent_conversation_id is not None:
                from omnigent.factory.access import inherited_board

                try:
                    # The walk reuses this request's parent rows and reads the family's
                    # owner once, together with its grants, behind the live gate.
                    inherited = await asyncio.to_thread(
                        inherited_board,
                        factory,
                        conv,
                        None,
                        ancestry=ancestry,
                        owner_is_root=self.permission_store is not None,
                    )
                except OmnigentError as exc:
                    if exc.code != ErrorCode.FORBIDDEN:
                        raise HTTPException(403, "Factory isn't on for this session") from None
                    raise
                project, lineage_cap = inherited.project, inherited.level_cap
                owner = inherited.owner
                # The tool call in this request reuses the board instead of reading it again.
                request.state.factory_inherited_board = (conv.id, inherited)
            else:
                if self.permission_store is not None:
                    bounded_owner = await asyncio.to_thread(
                        self.conversation_store.get_session_owner_bounded,
                        conv.root_conversation_id,
                    )
                    if not bounded_owner.complete:
                        raise OmnigentError(
                            "The session owner cannot be resolved within the grant limit",
                            code=ErrorCode.FORBIDDEN,
                        )
                    owner = bounded_owner.user_id
                project = await asyncio.to_thread(factory.session_events_project, conv.project_id)
            if project is None:
                raise HTTPException(403, "Factory isn't on for this session")
            request.state.factory_credential_owner = owner
            from omnigent.factory.notifications import LEVEL_CAP_ACTOR_KEY
            from omnigent.server.factory_turn_cap import effective_level_cap, enabled
            from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL

            if enabled(request.app, owner):
                try:
                    cap = effective_level_cap(conv.labels, forwarded=True, actor=actor)
                    if cap is not None:
                        actor = {**(actor or {}), LEVEL_CAP_ACTOR_KEY: str(cap)}
                    forwarded_cap = bool(conv.labels.get(FORWARDED_INPUT_CAP_LABEL))
                except OmnigentError as exc:
                    tool_error = exc.message
            if lineage_cap is not None and tool_error is None:
                # A child never works above the lowest cap along its parents.
                from omnigent.factory.access import lowest_level
                from omnigent.factory.notifications import read_level_cap

                own = (actor or {}).get(LEVEL_CAP_ACTOR_KEY)
                cap = lowest_level(None if own is None else read_level_cap(own), lineage_cap)
                actor = {**(actor or {}), LEVEL_CAP_ACTOR_KEY: str(cap)}

        return McpPolicyContext(
            conv,
            MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry"),
            None,
            registry_user(_build_actor(caller)),
            actor,
            tool_error,
            forwarded_cap,
            factory_project=project,
        )

    async def list_tools(
        self, request: Request, context: McpPolicyContext
    ) -> list[dict[str, Any]]:
        if context.service is None:
            return request.app.state.factory.tool_schemas()
        backend = gateway_backend(request.app.state.mcp_registry, request.app.state)
        tools = await backend.list_tools(context.service, context.credential_user)
        allowed = context.service.allowed_tool_names(context.config.tools)
        return [t.model_dump(by_alias=True, exclude_none=True) for t in tools if t.name in allowed]

    async def call_tool(
        self,
        request: Request,
        context: McpPolicyContext,
        rpc_id: int | str | None,
        params: dict[str, Any],
        *,
        required_policies: tuple[str, ...] = (),
    ) -> Response:
        tool_error = context.tool_error
        if (
            tool_error is None
            and context.service is None
            and params["name"] == "session_interrupt"
        ):
            from omnigent.factory.tools import FactoryTools

            tool_error = await FactoryTools(request.app.state.factory).preflight_interrupt(
                context.conversation, params.get("arguments", {}), context.policy_actor, request
            )
        if tool_error is not None:
            return _mcp_ok_response(
                rpc_id,
                {
                    "content": [{"type": "text", "text": tool_error}],
                    "isError": True,
                },
            )
        if context.service is None and params["name"] == "session_prompt_answer":
            from omnigent.factory.tools import FactoryTools

            tool_error = await FactoryTools(request.app.state.factory).preflight_prompt_answer(
                context.conversation,
                params.get("arguments", {}),
                context.policy_actor,
                request,
                project=context.factory_project,
            )
            if tool_error is not None:
                return _mcp_ok_response(
                    rpc_id,
                    {
                        "content": [{"type": "text", "text": tool_error}],
                        "isError": True,
                    },
                )
        name = f"{context.config.name}__{params['name']}"
        actor = context.policy_actor
        turn_id = request.headers.get("X-Omnigent-Turn-Id")
        item_id = request.headers.get("X-Omnigent-Turn-Item-Id")
        if (
            context.service is None
            and turn_id
            and item_id
            and params["name"]
            in {
                "ticket_create",
                "ticket_update",
                "ticket_comment",
                "ticket_link_session",
                "ticket_unlink_session",
                "project_ticket_file",
                "identity_create",
                "identity_update",
                "identity_session",
                "artifact_save",
                "link_save",
                "link_update",
                "file_comments",
                "session_interrupt",
                "reviewer_set",
                "home_space_set",
                "stages_set",
                "slack_thread_reply_slot",
                "slack_thread_reply_record",
                "line_stats_record",
                "kpis_set",
                "work_rules_set",
                "mandate_propose",
                "memory_write",
                "memory_edit",
                "memory_delete",
            }
            and not (
                params["name"] == "file_comments"
                and params.get("arguments", {}).get("action") == "list"
            )
            # Only the running turn's opener counts, and that's known without a query.
            and _session_active_response_cache.get(context.conversation.id) == turn_id
            and _session_response_opener_cache.get(context.conversation.id) == (turn_id, item_id)
        ):
            item = await asyncio.to_thread(
                self.conversation_store.get_item,
                context.conversation.id,
                item_id,
                reject_ambiguous=True,
            )
            if (
                item is not None
                and item.type == "message"
                and isinstance(item.data, MessageData)
                and item.data.role == "user"
                and _session_active_response_cache.get(context.conversation.id) == turn_id
                and _session_response_opener_cache.get(context.conversation.id)
                == (turn_id, item_id)
                and item.created_by
            ):
                author_allowed = (
                    item.created_by == context.authorized_caller
                    or self.permission_store is None
                    or await asyncio.to_thread(
                        check_session_access,
                        item.created_by,
                        context.conversation.id,
                        LEVEL_EDIT,
                        self.permission_store,
                        self.conversation_store,
                        conversation=context.conversation,
                        ancestry=context.ancestry,
                    )
                )
                if (
                    author_allowed
                    and _session_active_response_cache.get(context.conversation.id) == turn_id
                    and _session_response_opener_cache.get(context.conversation.id)
                    == (turn_id, item_id)
                ):
                    actor = {**(actor or {}), "run_as": item.created_by}
                    if params["name"] in {
                        "home_space_set",
                        "ticket_create",
                        "ticket_update",
                        "ticket_comment",
                        "project_ticket_file",
                    }:
                        # Preserve verified opener attribution across a changed turn label.
                        from omnigent.factory.notifications import OPENER_PROOF_ACTOR_KEY

                        actor[OPENER_PROOF_ACTOR_KEY] = item.created_by

        async def execute(
            arguments: dict[str, Any], execution_actor: dict[str, str] | None
        ) -> dict[str, Any]:
            if context.service is None:
                result = await request.app.state.factory.call_tool(
                    context.conversation,
                    params["name"],
                    arguments,
                    execution_actor,
                    request=request,
                )
                if context.forwarded_cap and result.get("isError"):
                    from omnigent.server.factory_turn_cap import REMEDY

                    output = result.get("result", {}).get("output")
                    if isinstance(output, str):
                        result["result"]["output"] = f"{output}. {REMEDY}"
                return result
            return await execute_registry_tool(
                request,
                context.conversation,
                context.config,
                name,
                arguments,
                context.credential_user,
                team_checked=context.team_checked,
            )

        return await _handle_mcp_tools_call(
            rpc_id,
            context.conversation.id,
            {**params, "name": name},
            self.conversation_store,
            self.agent_store,
            None,
            actor=actor,
            credential_user=context.credential_user,
            request=request,
            execute_tool=execute,
            ancestry=context.ancestry,
            authorized_caller=context.authorized_caller,
            required_policies=required_policies,
        )
