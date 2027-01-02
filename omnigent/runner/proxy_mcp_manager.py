"""Runner-side MCP proxy manager.

Registry services use ``POST /v1/mcp/{service}`` with session context for
server policy enforcement. Existing runner-local tools and custom MCPs use
``POST /v1/sessions/{session_id}/mcp``. Both speak JSON-RPC 2.0.

The server applies TOOL_CALL and TOOL_RESULT policies around execution.
:class:`ProxyMcpManager` implements the same public
interface as :class:`omnigent.runner.mcp_manager.RunnerMcpManager` so
it can be substituted transparently at every dispatch site in
``runner/app.py``.

When to use each implementation:

- **AP mode** (out-of-process runner paired with Omnigent server):
  ``ProxyMcpManager(session_id, server_client)`` — all tool calls flow
  through the Omnigent server, policy enforced centrally.
- **No-AP / test mode**:
  ``RunnerMcpManager(stdio_cwd=...)`` — direct MCP connections, runner
  enforces policy locally via :class:`RunnerToolPolicyGate`.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import uuid
from collections.abc import Callable, Coroutine, Mapping
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from time import monotonic
from typing import Any, cast

import httpx

from omnigent.debug_logging import debug_event
from omnigent.mcp_selection import FACTORY_MCP_SERVICE, mcp_service_path
from omnigent.native.input_diagnostics import input_attributes
from omnigent.native.unprompted_tools import POLICY_REVIEWED_AUTOMATION_TOOLS
from omnigent.runner import pending_approvals
from omnigent.runner.identity import (
    ACTIVE_WATCHES_HEADER,
    CLAUDE_SDK_PREAPPROVED_HEADER,
    GUARDED_TASK_CHANGE_HEADER,
    GUARDED_TASK_CHANGE_SDK_V1,
    GUARDED_TASK_CHANGE_V1,
    ORCHESTRATION_SOURCE_HEADER,
)
from omnigent.runner.mcp_execution_registry import (
    MCP_LOCAL_EXECUTE_PARAM,
    MCP_LOCAL_EXECUTE_RESULT_TYPE,
    MCP_OPERATION_ID_PARAM,
    RUNNER_MCP_EXECUTION_DETACHED_CODE,
    McpExecutionRegistry,
    McpExecutionResult,
)
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.tool_dispatch import MCP_PROXY_CALL_TIMEOUT_S, MCP_PROXY_FORWARD_TIMEOUT_S
from omnigent.runtime.ask_only_mcp import PI_ASK_MCP_PATH_SUFFIX, ask_only_mcp_path
from omnigent.runtime.tool_call_deadline import cover_tool_call_deadline
from omnigent.spec.types import AgentSpec
from omnigent.util.http_retry import wait_out_rate_limits
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger(__name__)

_EventPublisher = Callable[[str, _JsonObject], None]
_LocalExecutor = Callable[[str, _JsonObject], Coroutine[Any, Any, McpExecutionResult]]
_SERVER_RECONNECT_WAIT_S = 120.0


def _json_object(value: object) -> _JsonObject | None:
    """Return a string-keyed object mapping when the value has that shape."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("_JsonObject", value)


def _response_json_object(response: httpx.Response) -> _JsonObject:
    """Decode one JSON-RPC response object."""
    value: object = response.json()
    result = _json_object(value)
    if result is None:
        raise ValueError("MCP proxy response must be a JSON object")
    return result


def _input_response(
    verdict: pending_approvals.Verdict,
    input_request: _JsonObject | None,
) -> _JsonObject:
    """
    Build the MRTR ``inputResponses`` entry for one resolved elicitation.

    Carries the person's ``content`` when the prompt collected fields, so a
    server that asked "which environment?" is told which one rather than
    only that someone said yes. The content arrives from a browser, so it is
    validated against the request's ``requestedSchema`` first — an answer
    that does not fit (undeclared keys, wrong types, values outside an enum)
    is not forwarded across the trust boundary; the entry declines rather
    than smuggling unvalidated fields or substituting an answer nobody gave.

    :param verdict: The resolved verdict for this elicitation.
    :param input_request: The ``inputRequests`` entry this verdict answers,
        carrying ``params.requestedSchema``; ``None`` when unavailable.
    :returns: The wire object for this elicitation id.
    """
    from omnigent.tools._elicitation_schema import (
        build_accept_content_from_schema,
        schema_requires_fields,
        validate_content_against_schema,
    )

    if not verdict.approved:
        return {"action": "decline"}
    # The Omnigent server always populates ``params.requestedSchema`` on its
    # InputRequiredResult; a missing schema with supplied content fails closed.
    params = _json_object(input_request.get("params")) if input_request else None
    schema = _json_object(params.get("requestedSchema")) if params else None
    schema_dict = cast("dict[str, object]", schema) if schema is not None else None
    content = validate_content_against_schema(verdict.content, schema_dict)
    if content is None and verdict.content:
        # An answer WAS given but does not conform — fail closed instead of
        # forwarding it or letting the server act on a value nobody chose.
        _logger.warning(
            "MCP proxy elicitation answer does not conform to the "
            "requestedSchema — declining instead of forwarding it"
        )
        return {"action": "decline"}
    if content is None and schema_requires_fields(schema_dict):
        # Nobody chose, but the server requires fields — the surface
        # collected none (a bare approve card, or the REPL's y/n prompt).
        # Fall back to the schema auto-fill the inline path uses, so a
        # consent-shaped schema (e.g. the policy-ASK required boolean)
        # still accepts instead of inverting the person's answer.
        content = build_accept_content_from_schema(schema_dict) if schema_dict else None
        if content is None:
            # Nothing to fall back on either (e.g. a required free-form
            # field): an accept without the fields the server requires is
            # malformed — it rejects it and the MRTR retry loop spins — so
            # decline, matching the inline path's required-aware gate.
            _logger.info(
                "MCP proxy elicitation accepted with no content for a schema "
                "that requires fields — declining instead"
            )
            return {"action": "decline"}
    response: _JsonObject = {"action": "accept"}
    if content is not None:
        response["content"] = cast(object, content)
    return response


def _json_object_list(value: object) -> list[_JsonObject]:
    """Return only object entries from a JSON array."""
    if not isinstance(value, list):
        return []
    return [item for raw in value if (item := _json_object(raw)) is not None]


# How long a proxied call waits out a 429 before failing; an interactive turn is waiting.
_PROXY_RATE_LIMIT_BUDGET_S = 60.0


@dataclass(frozen=True)
class McpTurnContext:
    """The response and persisted input that opened it, captured before dispatch."""

    response_id: str
    opening_item_id: str

    @classmethod
    def from_input(
        cls, response_id: str | None, source: Mapping[str, object]
    ) -> McpTurnContext | None:
        """Leave turns without a persisted opener on the server's legacy fallback."""
        item_id = input_attributes(source).get("persisted_item_id")
        if not response_id or not isinstance(item_id, str):
            return None
        return cls(response_id, item_id)

    def headers(self) -> dict[str, str]:
        """Carry identifiers only; the server resolves and authorizes their author."""
        return {
            "X-Omnigent-Turn-Id": self.response_id,
            "X-Omnigent-Turn-Item-Id": self.opening_item_id,
        }


class ProxyMcpManager:
    """Routes runner-side MCP calls through the Omnigent server MCP proxy endpoint.

    Drop-in substitute for :class:`omnigent.runner.mcp_manager.RunnerMcpManager`
    used in Omnigent mode.  The runner creates one instance per session on first MCP use
    and passes it to :func:`omnigent.runner.tool_dispatch.execute_tool` in place
    of a direct manager.

    :param session_id: The AP-allocated session (conversation) id, e.g.
        ``"conv_abc123"``.  Used to build the proxy endpoint URL:
        ``/v1/sessions/{session_id}/mcp``.
    :param ap_client: An :class:`httpx.AsyncClient` pointed at the Omnigent server.
        Must already carry the runner's service auth (e.g. Databricks bearer
        token) so requests are accepted by the Omnigent server's auth middleware.
    """

    def __init__(
        self,
        session_id: str,
        ap_client: httpx.AsyncClient,
        publish_event: _EventPublisher | None = None,
        execution_registry: McpExecutionRegistry | None = None,
        reattach_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        compaction_admission_guard: Callable[[], bool] | None = None,
        turn_context: McpTurnContext | None = None,
        claude_sdk_preapproved: Callable[[], bool] | None = None,
        factory_role_automation: bool = False,
        local_executor: _LocalExecutor | None = None,
    ) -> None:
        """Create a proxy manager bound to one session.

        :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
        :param ap_client: HTTP client pointed at the Omnigent server.
        :param publish_event: Optional callback that puts an SSE event on
            the runner's per-session outbound queue.  Required for the
            approval flow so ``response.elicitation_resolved`` is emitted
            when the user decides (keeps the approval-badge counter in
            sync).  Pass ``None`` only in test contexts where the badge
            is irrelevant.
        :param execution_registry: Runner-owned MCP operations that a new
            server generation can reattach to after a tunnel replacement.
        :param reattach_client_factory: Open an isolated server connection for
            reattachment without disturbing requests on the shared client.
        :param compaction_admission_guard: Check the originating request after policy
            evaluation, before a deferred self-compaction request is admitted.
        :param turn_context: Immutable opening input identity, retained across retries.
        :param claude_sdk_preapproved: Check that this call's original worker still
            runs with Omnigent tools preapproved, including on an approval retry.
        :param factory_role_automation: Server-resolved active Factory role signal.
        :param local_executor: Runs a runner ``/mcp/execute`` body in process, so the
            server can return runner-local tools for execution here after policy.
        """
        self._session_id = session_id
        self._omnigent_client = ap_client
        self._publish_event = publish_event
        self._execution_registry = execution_registry
        self._reattach_client_factory = reattach_client_factory
        self._compaction_admission_guard = compaction_admission_guard
        self._turn_context = turn_context
        self._claude_sdk_preapproved = claude_sdk_preapproved
        self._factory_role_automation = factory_role_automation
        self._local_executor = local_executor
        self._registry_services: set[str] = set()

    @property
    def _mcp_url(self) -> str:
        """MCP proxy endpoint URL for this session.

        :returns: Path string, e.g. ``"/v1/sessions/conv_abc123/mcp"``.
        """
        return f"/v1/sessions/{self._session_id}/mcp"

    async def schemas_for(self, spec: AgentSpec) -> McpSchemasResult:
        """Expose selected services using per-service discovery and runner namespaces."""
        self._registry_services = {c.name for c in spec.mcp_servers if c.transport == "registry"}
        schemas: list[_JsonObject] = []
        names: set[str] = set()
        failures: dict[str, str] = {}
        routes: list[str | None] = []
        routes.extend(sorted(self._registry_services))
        if any(c.transport != "registry" for c in spec.mcp_servers):
            routes.insert(0, None)
        # The whole pass waits out a rate limit for one budget, so a sustained limit can't
        # hold up turn start once per service. Past it, a refused list fails open at once.
        deadline = monotonic() + _PROXY_RATE_LIMIT_BUDGET_S
        for service in routes:
            result = await self._schemas_at(service, budget_s=deadline - monotonic())
            for schema in result.schemas:
                name = schema.get("name")
                if not isinstance(name, str):
                    continue
                if service is None and name.split("__", 1)[0] in self._registry_services:
                    continue
                schemas.append(schema)
                names.add(name)
            failures.update(result.failures)
        return McpSchemasResult(schemas=schemas, tool_names=names, failures=failures)

    async def _schemas_at(self, service: str | None, *, budget_s: float) -> McpSchemasResult:
        """Discover one service, adding its namespace for the harness.

        ``None`` selects the existing session proxy for runner-local tools.

        :param budget_s: Seconds left to wait out a rate limit; at 0 or less, sent once.
        """
        payload: _JsonObject = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {} if service else {"_omnigent_skip_registry": True},
        }

        async def send() -> httpx.Response:
            return await self._omnigent_client.post(
                mcp_service_path(service) if service else self._mcp_url,
                json=payload,
                headers={"X-Omnigent-Session-Id": self._session_id} if service else {},
                timeout=30.0,
            )

        try:
            # A rate limiter refuses before the server reads the request, so wait it out.
            resp = await (
                wait_out_rate_limits(send, budget_s=budget_s) if budget_s > 0 else send()
            )
            resp.raise_for_status()
            data = _response_json_object(resp)
        except Exception as exc:  # noqa: BLE001 — network + HTTP errors all surface as failures
            _logger.warning(
                "ProxyMcpManager tools/list failed for session %r: %s",
                self._session_id,
                exc,
            )
            return McpSchemasResult(
                schemas=[],
                tool_names=set(),
                failures={service or "proxy": f"{type(exc).__name__}: {exc}"},
            )

        if "error" in data:
            err = _json_object(data.get("error"))
            msg = (
                f"MCP proxy error {err.get('code')}: {err.get('message')}"
                if err is not None
                else "MCP proxy returned a non-object RPC error"
            )
            _logger.warning(
                "ProxyMcpManager tools/list returned RPC error for session %r: %s",
                self._session_id,
                msg,
            )
            return McpSchemasResult(
                schemas=[],
                tool_names=set(),
                failures={service or "proxy": msg},
            )

        result = _json_object(data.get("result"))
        if result is None:
            msg = "MCP proxy returned a non-object tools/list result"
            _logger.warning(
                "ProxyMcpManager tools/list returned malformed result for session %r",
                self._session_id,
            )
            return McpSchemasResult(
                schemas=[],
                tool_names=set(),
                failures={service or "proxy": msg},
            )
        tools_list = _json_object_list(result.get("tools"))
        schemas: list[_JsonObject] = []
        tool_names: set[str] = set()
        for tool in tools_list:
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                continue
            if service:
                name = f"{service}__{name}"
            # The Omnigent server returns ``inputSchema`` (JSON Schema from MCP).
            # Convert to the ``parameters`` key expected by LLM providers,
            # normalizing the same way RunnerMcpManager does via
            # _normalize_input_schema (ensure ``properties`` key is present).
            raw_schema = _json_object(tool.get("inputSchema"))
            parameters: _JsonObject
            if raw_schema is None:
                parameters = {"type": "object", "properties": {}}
            elif raw_schema.get("type") == "object" and "properties" not in raw_schema:
                parameters = {**raw_schema, "properties": {}}
            else:
                parameters = raw_schema
            description = tool.get("description")
            schema: _JsonObject = {
                "type": "function",
                "name": name,
                "description": description if isinstance(description, str) else "",
                "parameters": parameters,
            }
            schemas.append(schema)
            tool_names.add(name)

        return McpSchemasResult(schemas=schemas, tool_names=tool_names, failures={})

    async def call_tool(
        self,
        spec: AgentSpec | None,
        tool_name: str,
        arguments: _JsonObject,
    ) -> str:
        """Dispatch a tool call via the Omnigent server MCP proxy (``tools/call``).

        Sends a ``tools/call`` JSON-RPC 2.0 request.  The Omnigent server enforces
        TOOL_CALL and TOOL_RESULT policies before forwarding to the real MCP
        server.

        **Local execution**: with a ``local_executor``, the server may return a
        runner-local tool after its TOOL_CALL gate to run here in process.

        **ASK policy / approval flow**: when the Omnigent server returns an
        ``InputRequiredResult`` (MCP MRTR spec), this method parks on the
        runner-side approval Future until the user accepts or declines, then
        retries once with the user's decision in ``inputResponses``.

        :param spec: Session selection used to route registry tools. When
            ``None``, reuse the selection from the last schema discovery.
        :param tool_name: Tool name as seen by the LLM, e.g.
            ``"github__search"`` or ``"sys_os_read"``.
        :param arguments: Decoded tool arguments dict.
        :returns: Tool output string.  On denial the Omnigent server returns an
            MCP error response which is converted here to a JSON error string
            so the harness can feed it to the LLM as a tool result.
        :raises RuntimeError: On network failure or unexpected protocol errors.
        """
        if spec is not None:
            self._registry_services = {
                c.name for c in spec.mcp_servers if c.transport == "registry"
            }
            # Same owner as runner routing: the longest matching ``<server>__`` prefix.
            owner = max(
                (c for c in spec.mcp_servers if tool_name.startswith(f"{c.name}__")),
                key=lambda c: len(c.name),
                default=None,
            )
            if owner is not None and owner.timeout is not None:
                cover_tool_call_deadline(owner.timeout)

        operation_id = f"mcpop_{uuid.uuid4().hex}"
        registry = self._execution_registry
        if registry is not None:
            registry.retain_operation(
                self._session_id,
                operation_id,
                can_execute=self._compaction_admission_guard
                if tool_name == "sys_session_compact"
                else None,
            )
        try:
            if tool_name != "sys_watch_set":
                return await self._call_tool_with_operation(tool_name, arguments, operation_id)
            from omnigent.runner.watch import watch_admission

            with watch_admission(self._session_id, operation_id) as watches_before:
                return await self._call_tool_with_operation(
                    tool_name, arguments, operation_id, watches_before=watches_before
                )
        finally:
            if registry is not None:
                registry.release_operation(self._session_id, operation_id)

    async def _call_tool_with_operation(
        self,
        tool_name: str,
        arguments: _JsonObject,
        operation_id: str,
        *,
        watches_before: Callable[[], int] | None = None,
    ) -> str:
        """Run one proxy call under an already-retained operation id.

        :param watches_before: For ``sys_watch_set``, counts the watches the server
            should treat as running ahead of this one.
        """
        request_id = 1
        service, separator, upstream_name = tool_name.partition("__")
        managed = bool(separator and service in self._registry_services)
        wire_name = upstream_name if managed else tool_name
        url = ask_only_mcp_path(mcp_service_path(service) if managed else self._mcp_url)
        headers = self._turn_context.headers() if self._turn_context is not None else {}
        if self._factory_role_automation and tool_name in POLICY_REVIEWED_AUTOMATION_TOOLS:
            headers[ORCHESTRATION_SOURCE_HEADER] = self._session_id
        if managed:
            headers["X-Omnigent-Session-Id"] = self._session_id

        def request_headers() -> dict[str, str]:
            if not managed and tool_name in (
                "sys_scheduled_task_create",
                "sys_scheduled_task_update",
            ):
                sdk = self._claude_sdk_preapproved
                return {
                    **headers,
                    # Send the same bound origin as the scheduled-task write for Manager checks.
                    ORCHESTRATION_SOURCE_HEADER: self._session_id,
                    GUARDED_TASK_CHANGE_HEADER: GUARDED_TASK_CHANGE_SDK_V1
                    if sdk and sdk()
                    else GUARDED_TASK_CHANGE_V1,
                }
            if not managed and tool_name in ("sys_watch_set", "sys_reminder_set"):
                sdk = self._claude_sdk_preapproved
                wakeup_headers = dict(headers)
                if sdk and sdk():
                    wakeup_headers[CLAUDE_SDK_PREAPPROVED_HEADER] = "1"
                if watches_before is not None:
                    wakeup_headers[ACTIVE_WATCHES_HEADER] = str(watches_before())
                return wakeup_headers
            return headers

        def _record_failure(
            exc: BaseException | None,
            *,
            phase: str,
            request_generation: int,
            started: float,
            response: httpx.Response | None = None,
            reattach_trigger: str | None = None,
        ) -> None:
            # Diagnostics must preserve the original failure and replay policy.
            with suppress(Exception):
                upstream_request_id = None
                if response is not None:
                    raw_id = response.headers.get("x-request-id", "")
                    try:
                        if len(raw_id) in {32, 36}:
                            upstream_request_id = str(uuid.UUID(raw_id))
                    except ValueError:
                        pass
                registry = self._execution_registry
                _logger.warning(
                    "MCP proxy call failed",
                    extra=debug_event(
                        "mcp_proxy_call_failed",
                        session_id=self._session_id,
                        operation_id=operation_id,
                        jsonrpc_request_id=request_id,
                        proxy_route="registry" if managed else "session",
                        failure_phase=phase,
                        exception_type=type(exc).__name__[:80] if exc is not None else "none",
                        http_status=response.status_code if response is not None else None,
                        upstream_request_id=upstream_request_id,
                        server_generation=request_generation,
                        observed_server_generation=pending_approvals.current_server_generation(),
                        operation_retained=registry is not None
                        and registry.has_operation(self._session_id, operation_id),
                        reattach_trigger=reattach_trigger[:80]
                        if reattach_trigger is not None
                        else None,
                        phase_elapsed_ms=round((monotonic() - started) * 1000),
                    ),
                )

        local_executor = None if managed or "__" in tool_name else self._local_executor

        def _call_params(**extra: object) -> _JsonObject:
            params: _JsonObject = {
                "name": wire_name,
                "arguments": arguments,
                MCP_OPERATION_ID_PARAM: operation_id,
                **extra,
            }
            if local_executor is not None:
                params[MCP_LOCAL_EXECUTE_PARAM] = True
            return params

        def _initial_payload() -> _JsonObject:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": _call_params(),
            }

        reattaching = False

        async def _wait_to_reattach(
            request_generation: int,
            cause: BaseException | None = None,
            *,
            response: httpx.Response | None = None,
        ) -> None:
            nonlocal reattaching
            started = monotonic()
            trigger = type(cause).__name__ if cause is not None else "detached_response"
            registry = self._execution_registry
            if registry is None or not registry.has_operation(self._session_id, operation_id):
                _record_failure(
                    cause,
                    phase="server_reattach",
                    request_generation=request_generation,
                    started=started,
                    response=response,
                    reattach_trigger=trigger,
                )
                raise RuntimeError(
                    f"MCP proxy call for tool {tool_name!r} in session "
                    f"{self._session_id!r} lost its server without a reserved "
                    "runner operation"
                ) from cause
            try:
                await pending_approvals.wait_for_server_reconnect(
                    request_generation,
                    timeout_seconds=_SERVER_RECONNECT_WAIT_S,
                )
            except TimeoutError as reconnect_exc:
                _record_failure(
                    reconnect_exc,
                    phase="server_reattach",
                    request_generation=request_generation,
                    started=started,
                    response=response,
                    reattach_trigger=trigger,
                )
                raise RuntimeError(
                    f"MCP proxy call for tool {tool_name!r} in session "
                    f"{self._session_id!r} lost its server and no replacement "
                    f"connected within {_SERVER_RECONNECT_WAIT_S:.0f}s"
                ) from reconnect_exc

            reattaching = True

        payload = _initial_payload()
        approval_retries = 0

        while True:
            request_generation = pending_approvals.current_server_generation()
            started = monotonic()
            failure_phase = "transport"
            resp: httpx.Response | None = None
            try:
                # A pooled HTTP connection can still lead to the previous replica.
                client_context = (
                    self._reattach_client_factory()
                    if reattaching and not managed and self._reattach_client_factory is not None
                    else nullcontext(self._omnigent_client)
                )
                async with client_context as request_client:
                    # A rate limiter refuses before the server takes the call, so waiting
                    # it out can't run the tool twice.
                    resp = await wait_out_rate_limits(
                        lambda client=request_client, body=payload: client.post(
                            url,
                            json=body,
                            headers=request_headers(),
                            # Short connect timeout still fails fast on an unreachable
                            # server; the read timeout covers ordinary proxy request
                            # hangs. Sub-agent dispatch returns an async handle
                            # immediately and no longer holds this call for a child turn.
                            timeout=httpx.Timeout(
                                connect=10.0,
                                read=MCP_PROXY_CALL_TIMEOUT_S,
                                write=10.0,
                                pool=10.0,
                            ),
                        ),
                        budget_s=_PROXY_RATE_LIMIT_BUDGET_S,
                    )
                failure_phase = "http_status"
                resp.raise_for_status()
                failure_phase = "response_decode"
                data = _response_json_object(resp)
            except httpx.TransportError as exc:
                if managed:
                    _record_failure(
                        exc,
                        phase=failure_phase,
                        request_generation=request_generation,
                        started=started,
                    )
                    raise RuntimeError(
                        "MCP gateway transport failed; completion is unknown. "
                        "Call was not retried."
                    ) from exc
                await _wait_to_reattach(request_generation, exc)
                # Reattach the new server generation to the same runner-owned
                # operation. A fresh JSON-RPC id distinguishes this transport
                # attempt; the operation id prevents external work from replaying.
                request_id += 1
                payload = cast("_JsonObject", {**payload, "id": request_id})
                continue
            except Exception as exc:
                _record_failure(
                    exc,
                    phase=failure_phase,
                    request_generation=request_generation,
                    started=started,
                    response=resp,
                )
                # Only a first send's refusal proves the tool didn't run; a reattach
                # follows a send whose outcome is unknown.
                if resp is not None and resp.status_code == 429 and not reattaching:
                    raise RuntimeError(
                        f"Tool {tool_name!r} wasn't run: the server is rate limiting this "
                        "session. Try again shortly."
                    ) from exc
                if (
                    resp is not None
                    and resp.status_code == 404
                    and url.endswith(PI_ASK_MCP_PATH_SUFFIX)
                    and not reattaching
                ):
                    raise RuntimeError(
                        f"Tool {tool_name!r} wasn't run: this Omnigent server can't ask "
                        "before it in Pi's ask mode. Update the server."
                    ) from exc
                raise RuntimeError(
                    f"MCP proxy call failed for tool {tool_name!r} in session "
                    f"{self._session_id!r}: {exc}"
                ) from exc

            if "error" in data:
                err = _json_object(data.get("error"))
                if err is None:
                    raise RuntimeError(
                        f"MCP proxy returned a non-object RPC error for tool {tool_name!r}"
                    )
                code = err.get("code")
                msg = err.get("message", "")
                if code == RUNNER_MCP_EXECUTION_DETACHED_CODE:
                    await _wait_to_reattach(request_generation, response=resp)
                    request_id += 1
                    payload = cast("_JsonObject", {**payload, "id": request_id})
                    continue
                # -32000 is the MCP convention for server-defined errors (tool
                # denials, tool errors).  Return as a JSON error string so the
                # harness feeds the refusal back to the LLM rather than raising.
                if code == -32000:
                    return json.dumps({"error": msg})
                raise RuntimeError(
                    f"MCP proxy protocol error {code} for tool {tool_name!r}: {msg}"
                )

            result = _json_object(data.get("result"))
            if result is None:
                raise RuntimeError(
                    f"MCP proxy returned a non-object result for tool {tool_name!r}"
                )

            # ── ASK: Omnigent server returned InputRequiredResult ───────────────
            # Park for user approval and retry with inputResponses per the
            # MCP Multi Round-Trip Requests spec.
            if result.get("resultType") == "input_required":
                if approval_retries >= 1:
                    # Guard against unexpected re-elicitation after one retry.
                    return json.dumps({"error": "Approval loop exceeded"})

                input_requests = _json_object(result.get("inputRequests"))
                if input_requests is None:
                    input_requests = {}
                request_state_value = result.get("requestState")
                request_state = request_state_value if isinstance(request_state_value, str) else ""
                # The Omnigent server uses the elicitation_id as the key in
                # inputRequests (MRTR spec: keys are server-assigned and the
                # client CAN read them — only requestState is opaque).
                elicitation_id = next(iter(input_requests), "")
                if not elicitation_id:
                    return json.dumps(
                        {"error": "Approval required but no elicitation in inputRequests"}
                    )

                publisher: _EventPublisher = (
                    self._publish_event
                    if self._publish_event is not None
                    else (lambda _s, _e: None)
                )
                try:
                    verdict = await pending_approvals.wait_for_user_verdict(
                        elicitation_id=elicitation_id,
                        conversation_id=self._session_id,
                        publish_event=publisher,
                        retry_on_server_reconnect=True,
                    )
                except pending_approvals.ServerReconnected:
                    # requestState and its elicitation id belong to the server
                    # generation that issued them. Re-run the original call so
                    # the connected generation can create an answerable gate.
                    request_id += 1
                    payload = _initial_payload()
                    continue

                request_id += 1
                payload = {
                    "jsonrpc": "2.0",
                    "id": request_id,  # MRTR retry MUST use a different id
                    "method": "tools/call",
                    "params": _call_params(
                        requestState=request_state,
                        inputResponses={
                            elicitation_id: _input_response(
                                verdict, _json_object(input_requests.get(elicitation_id))
                            ),
                        },
                    ),
                }
                approval_retries += 1
                continue

            if (
                local_executor is not None
                and result.get("resultType") == MCP_LOCAL_EXECUTE_RESULT_TYPE
            ):
                return await self._execute_locally(local_executor, result, tool_name)

            # ── Normal result (ALLOW or post-approval execution) ──────────
            content = result.get("content", [])
            is_error = result.get("isError", False)
            if isinstance(content, list):
                parts: list[str] = []
                for raw_block in content:
                    block = _json_object(raw_block)
                    if block is None or block.get("type") != "text":
                        continue
                    block_text = block.get("text")
                    if isinstance(block_text, str):
                        parts.append(block_text)
                text = "\n".join(p for p in parts if p)
                if is_error:
                    return json.dumps({"error": text})
                if managed and service == FACTORY_MCP_SERVICE and wire_name == "ticket_get_url":
                    from omnigent.runner.factory_ticket_links import complete_ticket_url

                    return complete_ticket_url(
                        self._omnigent_client,
                        self._session_id,
                        text,
                        generation=request_generation,
                    )
                return text if text else json.dumps(result)
            return json.dumps(result)

    async def _execute_locally(
        self, local_executor: _LocalExecutor, directive: _JsonObject, tool_name: str
    ) -> str:
        """
        Run a tool the server's policy gate returned for execution on this runner.

        It runs in a fresh context, as the server's tunneled request would.

        :param local_executor: Runs the ``/mcp/execute`` body in process.
        :param directive: The server's ``local_execute`` result.
        :param tool_name: Tool name as seen by the LLM, e.g. ``"sys_os_read"``.
        :returns: The tool output string.
        """
        body = _json_object(directive.get("execute"))
        if body is None:
            raise RuntimeError("MCP proxy returned a local execution without a body")
        try:
            execution = await asyncio.wait_for(
                asyncio.create_task(
                    local_executor(self._session_id, body), context=contextvars.Context()
                ),
                MCP_PROXY_FORWARD_TIMEOUT_S,
            )
        except Exception:
            _logger.warning("Runner MCP local execute failed", exc_info=True)
            return json.dumps({"error": "Runner MCP execute failed."})
        if execution.status_code != 200:
            return json.dumps({"error": "Runner MCP execute failed."})
        error = _json_object(execution.content.get("error"))
        if error is not None:
            message = error.get("message", "unknown error")
            if error.get("code", -32000) != -32000:
                code = error.get("code")
                raise RuntimeError(
                    f"MCP proxy protocol error {code} for tool {tool_name!r}: {message}"
                )
            return json.dumps({"error": message})
        result = _json_object(execution.content.get("result")) or {}
        output = result.get("output", "")
        if isinstance(output, str) and output:
            return output
        return json.dumps({"content": [{"type": "text", "text": output}]})

    async def prewarm(self, spec: AgentSpec) -> None:
        """No-op — the Omnigent server warms connections lazily via ServerMcpPool.

        :param spec: Ignored.
        """
        del spec

    async def shutdown(self) -> None:
        """No-op — the Omnigent server owns and manages MCP connections."""
