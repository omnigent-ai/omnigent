"""PiExecutor: run agents through the Pi coding agent's RPC mode.

Spawns Pi (``pi --mode rpc``) as a subprocess and communicates via a JSONL
protocol over stdin/stdout.  Pi manages its own agent loop, tool execution,
context window, and compaction internally.  This executor translates the Pi
event stream into Omnigent ExecutorEvents.

Omnigent tools are bridged into Pi via a generated JavaScript extension
that registers each tool with ``pi.registerTool()``.  Tool execution is
proxied over a local TCP socket to the Omnigent Python process, so
policies, history recording, sub-agents, runtime, and all other Omnigent
features work exactly as they do with the Claude SDK and Codex harnesses.

When ``os_env`` is set, the Pi subprocess is wrapped in the same
sandbox used for other harnesses.

Databricks support: a temporary ``models.json`` is generated with three
providers (OpenAI Responses for GPT, Anthropic Messages for Claude, and
OpenAI Completions for others) and ``PI_CODING_AGENT_DIR`` is set so Pi
picks it up.

Requirements:
    The ``pi`` CLI must be installed and on PATH. Pi >= 0.80.4 reports
    ``agent_settled``, which this executor uses as the turn boundary; older
    builds end a turn at ``agent_end`` and can return before an automatic
    retry or compaction finishes.

Environment (Databricks):
    DATABRICKS_CONFIG_PROFILE — optional Databricks profile selector
    ~/.databrickscfg          — host + token profile for workspace access
    (or ~/.databrickscfg with a profile containing host + token)
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import itertools
import json
import logging
import math
import os
import pathlib
import re
import secrets
import shlex
import shutil
import tempfile
import time
from asyncio import Queue, Task
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from importlib.resources import files
from typing import Any, NotRequired, Protocol, TypeAlias, TypedDict, cast
from urllib.parse import urlparse as _urlparse

from omnigent._platform import IS_WINDOWS
from omnigent.databricks_ai_gateway import (
    PI_AGENT,
    gateway_attribution_headers,
    is_databricks_anthropic_url,
    is_ug_route,
)
from omnigent.debug_logging import debug_event
from omnigent.harnesses.pi_native.credentials import (
    _databricks_workspace_url_for_gateway,
    _is_databricks_ai_gateway_url,
    global_pi_agent_dir,
)
from omnigent.inner._proc import (
    kill_tree,
    pipe_supervised_command,
    remember_process_group,
    spawn_kwargs,
)
from omnigent.inner.agent_env import clean_agent_env
from omnigent.inner.native_attachments import parse_data_uri
from omnigent.inner.pi_settings import PI_CONTEXT_FILE_NAMES
from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.models import model_catalog
from omnigent.models.model_metadata import ModelWireAPI
from omnigent.models.pi_model_compatibility import (
    SYSTEM_AI_RESPONSES_KEYWORDS,
    PiModelEntry,
    databricks_model_aliases,
    enrich_databricks_model_catalog,
    pi_generic_model_json_entry,
    pi_model_is_reasoning,
    pi_model_json_entry,
    pi_model_with_level_map,
    pi_model_with_thinking_defaults,
    unsupported_in_pi,
)
from omnigent.onboarding.provider_config import CHAT_WIRE_API, RESPONSES_WIRE_API
from omnigent.pi_prompt import pi_prompt_args
from omnigent.runner.identity import EXECUTION_SOURCE_ENV_VAR, OMNIGENT_SESSION_ENV_VAR
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.spec.types import RetryPolicy
from omnigent.telemetry.surface import harness_client_surface
from omnigent.util.json_types import JsonObject as _JsonObject
from omnigent.util.json_types import JsonValue
from omnigent.util.reasoning_effort import (
    EFFORT_CLEAR_VALUES,
    PI_EFFORTS,
    nearest_pi_thinking_level,
    to_pi_thinking_level,
    validate_effort,
)

from ._subprocess_lifecycle import close_subprocess_transport
from .async_utils import run_sync_on_thread
from .databricks_executor import _read_databrickscfg
from .datamodel import OSEnvSandboxSpec, OSEnvSpec
from .executor import (
    CONVERSATION_ID_EXTRA_KEY,
    CompactedMessages,
    CompactionComplete,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    pending_interruption_marker,
)
from .model_credential import _authoritative_expiry, static_printf_secret
from .sandbox import harness_sandbox_preparation, validate_harness_sandbox

logger = logging.getLogger(__name__)

_GATEWAY_AUTH_REFRESH_MS = 900_000
# Leave time for the bridge round trip within Pi's 10-second command deadline.
_GATEWAY_AUTH_TIMEOUT_S = 7
_GATEWAY_BRIDGE_TIMEOUT_S = 8
# Every refresh runs in its own task with this budget, so a helper slowed by a busy host
# or a slow workspace can finish after a bridge request has stopped waiting for it.
_GATEWAY_TURN_AUTH_TIMEOUT_S = 30
# Renew a token this long before its own expiry, so a slow renewal can still serve the
# old token. The Databricks CLI renews tokens that are within 5 minutes of expiry.
_GATEWAY_TOKEN_RENEW_BEFORE_EXPIRY_S = 300
# Least time between refreshes once a token is inside that window, for helpers that keep
# returning the same token until it expires.
_GATEWAY_TOKEN_MIN_RECHECK_S = 30
# Reuse a token after a slow refresh only while it stays valid for at least this long.
_GATEWAY_TOKEN_REUSE_MARGIN_S = 30
# Tool arguments can include files; match the other adapters' bounded stream limit.
_TOOL_REQUEST_LIMIT = 16 * 1024 * 1024
_TOOL_REQUEST_DRAIN_TIMEOUT_S = 2


class _GatewayAuthError(OSError):
    """Credential failure whose message is safe to show without redaction."""


class _GatewayAuthTimeout(_GatewayAuthError):
    """A refresh that ran out of time, which an unexpired token can cover."""


def _seconds_until_token_expiry(token: str) -> float | None:
    """Return the lifetime left by a JWT's unverified ``exp`` claim, or ``None``."""
    if token.count(".") != 2:
        return None
    now = time.time()
    try:
        expires_at = _authoritative_expiry(token, now=now, max_cache_age_s=math.inf)
    except ValueError:
        return None
    return expires_at - now if math.isfinite(expires_at) else None


def _consume_refresh_failure(refresh: asyncio.Task[str]) -> None:
    # A request that reused the old token no longer awaits this refresh.
    if not refresh.cancelled() and (error := refresh.exception()) is not None:
        logger.debug("Pi gateway credential refresh failed: %s", error)


# Each line of Pi's JSONL output; the event schema is owned by the Pi CLI
# not us, and varies across subcommands (response ack, message_update,
# tool_execution_start/end, agent_end, message_end, etc.).
CodexEvent: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


async def _fetch_shell_command_token(command: str, *, timeout_s: float | None = None) -> str:
    """Resolve a token with a deadline, without exposing helper output on failure.

    Framework-generated static-key commands (``printf %s <shlex.quote(key)>``)
    are decoded directly without spawning a shell so they work identically on
    Windows and POSIX. Dynamic commands run through ``sh -c`` whenever ``sh``
    is available (preserving the POSIX shell contract for generated commands
    such as ``databricks_bearer_token_command``), falling back to the Windows
    default shell (``cmd.exe`` / ``%COMSPEC%``) only on Windows hosts without
    ``sh`` on ``PATH``.
    """
    static_secret = static_printf_secret(command)
    if static_secret is not None:
        token = static_secret.strip()
        if not token:
            raise _GatewayAuthError("Pi gateway auth command returned an empty token")
        return token
    if timeout_s is None:
        timeout_s = _GATEWAY_AUTH_TIMEOUT_S
    sh_path = shutil.which("sh") if IS_WINDOWS else "sh"
    if sh_path is not None:
        process = await asyncio.create_subprocess_exec(
            *pipe_supervised_command(sh_path, "-c", command, discard_stderr=True),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **spawn_kwargs(),
        )
    else:
        process = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **spawn_kwargs(),
        )
    job_handle = None
    if IS_WINDOWS and process.pid is not None:
        from .windows_jobobject_sandbox import assign_pid_to_kill_on_close_job

        job_handle = assign_pid_to_kill_on_close_job(process.pid)
    remember_process_group(process)
    try:
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout_s)
        except (TimeoutError, asyncio.CancelledError):
            # Children may still hold stdout open after the helper shell exits.
            if job_handle is not None:
                job_handle.close()
                job_handle = None
            kill_tree(process)
            with contextlib.suppress(TimeoutError, OSError):
                await asyncio.wait_for(process.communicate(), timeout=1.0)
            killpg = None if IS_WINDOWS else getattr(os, "killpg", None)
            if killpg is not None and process.pid is not None:
                # Wait briefly for PID 1 to reap supervised children after SIGKILL.
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    try:
                        killpg(process.pid, 0)
                    except OSError:
                        break
                    await asyncio.sleep(0.01)
            raise
        if process.returncode != 0:
            raise _GatewayAuthError("Pi gateway auth command failed")
        token = stdout.decode().strip()
        if not token:
            raise _GatewayAuthError("Pi gateway auth command returned an empty token")
        return token
    except TimeoutError:
        raise _GatewayAuthTimeout("Pi gateway auth command timed out") from None
    finally:
        if job_handle is not None:
            job_handle.close()
        close_subprocess_transport(process)


def _write_gateway_auth_client(tmp_dir: str, port: int, token: str) -> pathlib.Path:
    """Copy Pi's credential client and write its private connection settings."""
    client_path = pathlib.Path(tmp_dir) / "gateway-auth.cjs"
    config_path = client_path.with_suffix(".json")
    config_path.write_text(
        json.dumps({"port": port, "token": token}),
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    resource = files("omnigent.resources.pi").joinpath("gateway_auth.cjs")
    client_path.write_bytes(resource.read_bytes())
    client_path.chmod(0o600)
    return client_path


class ToolExecutor(Protocol):
    """Tool bridge callback carrying Pi's ID independently of stdout event order."""

    def __call__(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
        /,
        *,
        call_id: str | None = None,
    ) -> Awaitable[dict[str, Any]] | dict[str, Any]: ...


# Native-tool policy gate wired by :class:`PiExecutor`. Invoked with a native
# (non-bridged) tool name + argument dict; returns ``{"block": bool, "reason":
# str}``. Pi's native tools (e.g. ``read``, enabled for skill loading) execute
# inside the Pi process and never traverse the bridged ``/mcp`` path, so the
# ``tool_call`` extension hook routes them here for a TOOL_CALL policy verdict.
NativePolicyGate: TypeAlias = Callable[  # type: ignore[explicit-any]
    [str, dict[str, Any]],
    Awaitable[dict[str, Any]] | dict[str, Any],
]

# ExecutorAdapter connects Pi dialogs to ctx.elicit. Return the typed result
# so the extension can handle a decline without aborting the turn.
FormElicitationHandler: TypeAlias = Callable[
    [str, ElicitationRequestParams], Awaitable[ElicitationResult]
]


class _PiProviderConfig(TypedDict):
    baseUrl: str
    apiKey: str
    api: str
    models: list[_JsonObject]
    authHeader: NotRequired[bool]
    compat: NotRequired[_JsonObject]
    headers: NotRequired[dict[str, str]]


class _PiModelsConfig(TypedDict):
    providers: dict[str, _PiProviderConfig]


class _PiMessageUsage(TypedDict):
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    model: str | None


class _PiTurnUsage(_PiMessageUsage):
    context_tokens: int


# ---------------------------------------------------------------------------
# TCP tool server — serves Omnigent tools to the Pi extension
# ---------------------------------------------------------------------------


def _safe_dumps(response: dict[str, Any], req_id: str | None) -> str:  # type: ignore[explicit-any]
    """Serialize a tool-server response, never raising on bad payloads.

    Tool callbacks may return values ``json.dumps`` can't encode (a
    ``datetime``, ``set``, ``bytes``, custom object, ...). Encoding happens
    on the response path *outside* :meth:`_ToolServer._execute`'s try, so an
    unguarded ``json.dumps`` would propagate and the connection would close
    with zero bytes written — leaving the JS ``callTool`` promise pending and
    hanging the entire Pi turn. Mirrors codex's ``_result_text`` guard: on a
    serialization failure, fall back to an ``{"error": ...}`` envelope so the
    client always receives a valid frame.

    :param response: The response dict to serialize.
    :param req_id: The originating request id, echoed back on the error
        envelope so the client correlates the failure with its call.
    :returns: A compact JSON string (no trailing newline).
    """
    try:
        return json.dumps(response, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        # Stringify ``req_id`` so the fallback envelope itself can never raise
        # on a non-serializable id (the caller passes a ``str`` today, but the
        # guard must hold for any future caller). ``None`` stays ``None`` so the
        # client still sees a null id rather than the literal "None".
        safe_id: str | None = req_id if req_id is None or isinstance(req_id, str) else str(req_id)
        return json.dumps(
            {"id": safe_id, "error": f"unserializable tool result: {exc}"},
            separators=(",", ":"),
        )


class _ToolServer:
    """Async TCP server that handles tool-call requests from the Pi extension.

    Protocol (JSONL over TCP):
        Request:  {"id":"...","token":"...","tool":"tool_name","args":{...}}
        Response: {"id":"...","result":{...}} or {"id":"...","error":"..."}

    The loopback socket is reachable by any co-located process, so every
    request must carry :attr:`token` (a per-server secret embedded only in
    the generated Pi extension); frames with a missing or wrong token are
    rejected before dispatch.
    """

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self._tool_executor: ToolExecutor | None = None
        # Policy gate for native (non-bridged) Pi tool calls, set by
        # :meth:`PiExecutor._ensure_tool_server`. ``None`` (single-process
        # / test paths) means native tool calls are not gated.
        self._policy_gate: NativePolicyGate | None = None
        # Per-server bearer token required on every request. Minted at
        # construction (never None) so auth is always enforced.
        self.token: str = secrets.token_urlsafe(32)
        self._gateway_auth: Callable[[], Awaitable[str]] | None = None
        self._clients: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        """Start listening on a random port. Returns the port number."""
        self._server = await asyncio.start_server(
            self._handle_client,
            "127.0.0.1",
            0,
            limit=_TOOL_REQUEST_LIMIT,
        )
        addr = self._server.sockets[0].getsockname()
        self.port = addr[1]
        logger.debug("PiExecutor tool server listening on port %d", self.port)
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        clients = list(self._clients)
        for client in clients:
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._clients.add(task)
        try:
            while True:
                try:
                    raw = await reader.readline()
                except ValueError:
                    logger.warning(
                        "Pi tool request exceeded the frame limit",
                        extra=debug_event(
                            "pi_tool_request_rejected",
                            request_limit_bytes=_TOOL_REQUEST_LIMIT,
                        ),
                    )
                    writer.write(
                        json.dumps(
                            {"error": f"tool request exceeds {_TOOL_REQUEST_LIMIT}-byte limit"}
                        ).encode()
                        + b"\n"
                    )
                    await writer.drain()
                    writer.write_eof()
                    # Unread input can reset the socket and discard the error response.
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(_TOOL_REQUEST_DRAIN_TIMEOUT_S):
                            while chunk := await reader.read(64 * 1024):
                                if b"\n" in chunk:
                                    break
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    request = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Authenticate before any dispatch; close the connection on
                # failure (unlike the malformed-frame ``continue`` below).
                if not self._token_ok(request.get("token")):
                    writer.write(
                        json.dumps(
                            {"id": request.get("id"), "error": "unauthorized"},
                            separators=(",", ":"),
                        ).encode("utf-8")
                        + b"\n"
                    )
                    await writer.drain()
                    break
                if request.get("kind") == "gateway_auth":
                    try:
                        if self._gateway_auth is None:
                            raise OSError("Pi gateway authentication is not configured")
                        async with asyncio.timeout(_GATEWAY_BRIDGE_TIMEOUT_S):
                            credential = await self._gateway_auth()
                        auth_response = {"token": credential}
                    except (OSError, TimeoutError) as exc:
                        error = str(exc) or "Pi gateway authentication timed out"
                        logger.warning("Pi gateway credential request failed: %s", error)
                        auth_response = {"error": error}
                    writer.write(json.dumps(auth_response).encode() + b"\n")
                    await writer.drain()
                    break
                raw_req_id = request.get("id")
                raw_tool_name = request.get("tool")
                # The Pi extension always supplies ``id`` and ``tool``
                # on a tool request. Drop malformed frames rather than
                # executing under an empty-string tool name.
                if not isinstance(raw_req_id, str) or not isinstance(raw_tool_name, str):
                    continue
                tool_args = request.get("args", {})
                if request.get("kind") == "policy_eval":
                    # The ``tool_call`` extension hook asks for a TOOL_CALL
                    # verdict on a native (non-bridged) tool — evaluate only,
                    # never execute (Pi runs the tool itself on ALLOW).
                    verdict = await self._evaluate_policy(raw_tool_name, tool_args)
                    response = {"id": raw_req_id, "verdict": verdict}
                else:
                    raw_call_id = request.get("call_id")
                    call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
                    response = await self._execute(raw_tool_name, tool_args, call_id=call_id)
                    response["id"] = raw_req_id
                # Serialize defensively: a tool result may carry a value
                # ``json.dumps`` can't encode (e.g. ``datetime``/``set``).
                # If it raises here — outside ``_execute``'s try — the frame
                # is never written and the JS ``callTool`` promise hangs the
                # whole turn (no ``data``/``error`` event). Always emit a JSON
                # frame: a serializable error envelope when the response can't
                # be encoded, mirroring codex's ``_result_text`` guard.
                out = _safe_dumps(response, raw_req_id) + "\n"
                writer.write(out.encode("utf-8"))
                await writer.drain()
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            writer.close()
            self._clients.discard(task)

    def _token_ok(self, presented: JsonValue) -> bool:
        """
        Validate a request's ``token`` against this server's secret.

        :param presented: The ``token`` field from the request JSON — a
            ``str`` when authenticated, any JSON type (or ``None``) on a
            malformed/forged frame, hence the ``isinstance`` guard.
        :returns: ``True`` only when *presented* is a string equal to
            :attr:`token`, compared in constant time.
        """
        return isinstance(presented, str) and hmac.compare_digest(presented, self.token)

    async def _execute(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        if self._tool_executor is None:
            return {"error": f"No tool executor for '{name}'"}
        try:
            raw = (
                self._tool_executor(name, args, call_id=call_id)
                if call_id is not None
                else self._tool_executor(name, args)
            )
            resolved = await raw if asyncio.iscoroutine(raw) or asyncio.isfuture(raw) else raw
            if not isinstance(resolved, dict):
                resolved = {"result": resolved}
            return {"result": resolved}
        except Exception as exc:  # noqa: BLE001 — tool errors are surfaced via the JSON response envelope
            return {"error": str(exc)}

    async def _evaluate_policy(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate a native (non-bridged) tool call against TOOL_CALL policy.

        Routes through the :attr:`_policy_gate` wired by
        :meth:`PiExecutor._ensure_tool_server`. Returns ``{"block": bool,
        "reason": str}``.

        Fail-open (allow) when no gate is wired or the gate raises: this
        mirrors the runner/scaffold policy-evaluation contract, which also
        defaults to ALLOW on a stalled or failed verdict so a transient
        Omnigent outage can't wedge the agent mid-turn.
        """
        if self._policy_gate is None:
            return {"block": False, "reason": ""}
        try:
            raw = self._policy_gate(name, args)
            resolved = await raw if asyncio.iscoroutine(raw) or asyncio.isfuture(raw) else raw
            if isinstance(resolved, dict):
                return {
                    "block": bool(resolved.get("block")),
                    "reason": str(resolved.get("reason") or ""),
                }
            return {"block": False, "reason": ""}
        except Exception as exc:  # noqa: BLE001 — fail-open; the verdict path must never wedge Pi
            logger.warning("Pi native-tool policy eval failed for %r: %s", name, exc)
            return {"block": False, "reason": ""}


# ---------------------------------------------------------------------------
# Pi extension generator — bridges Omnigent tools into Pi
# ---------------------------------------------------------------------------


def _sanitize_schema(schema: ToolSpec) -> ToolSpec:
    """Strip JSON Schema features unsupported by the OpenAI Responses/Completions APIs.

    Removes ``anyOf``, ``oneOf``, ``allOf``, ``examples``, ``default``,
    ``additionalProperties``, and ``$ref``.  Union keywords are collapsed
    to the first ``object`` branch when one exists (it carries the
    structured properties the model needs), else the first typed branch.
    This ensures the schema is accepted by Databricks serving endpoints.
    """
    if not isinstance(schema, dict):
        return schema
    result: ToolSpec = {}
    for key, value in schema.items():
        if key in ("examples", "default", "$ref", "additionalProperties"):
            continue
        if key in ("anyOf", "oneOf", "allOf"):
            # Prefer the object branch: collapsing to a primitive drops the properties.
            if isinstance(value, list) and value:
                typed = [c for c in value if isinstance(c, dict) and "type" in c]
                for candidate in typed:
                    if candidate["type"] == "object":
                        return _sanitize_schema(candidate)
                if typed:
                    return _sanitize_schema(typed[0])
            continue
        if key == "properties" and isinstance(value, dict):
            result[key] = {k: _sanitize_schema(v) for k, v in value.items()}
        elif key == "items" and isinstance(value, dict):
            result[key] = _sanitize_schema(value)
        else:
            result[key] = value
    return result


def _generate_extension_js(port: int, tool_schemas: list[ToolSpec], token: str) -> str:
    """Generate a JavaScript Pi extension that registers Omnigent tools.

    Each tool is forwarded to the TCP tool server at ``127.0.0.1:<port>``.

    :param port: TCP port the Omnigent tool server is listening on, e.g.
        ``54321``.
    :param tool_schemas: Omnigent tool schemas to register with Pi.
    :param token: The tool server's bearer token
        (:attr:`_ToolServer.token`), embedded in the extension and sent
        on every request so the server can authenticate this Pi process.
    """
    # Build tool descriptors for the JS code. ``ToolSpec`` is the
    # same JSON-shaped ``dict[str, Any]`` we consume.
    descriptors: list[ToolSpec] = []
    for s in tool_schemas:
        raw_name = s.get("name")
        # Pi requires a concrete name on each registered tool; skip
        # malformed entries rather than registering an unnamed tool.
        if not isinstance(raw_name, str) or not raw_name:
            continue
        raw_desc = s.get("description")
        # Description is optional; Pi's JS bridge expects ``str`` on
        # both ``description`` and ``promptSnippet``.
        desc: str = raw_desc if isinstance(raw_desc, str) else ""
        descriptors.append(
            {
                "name": raw_name,
                "description": desc,
                "promptSnippet": desc[:120],
                "parameters": _sanitize_schema(
                    s.get("parameters", {"type": "object", "properties": {}})
                ),
            }
        )
    tools_json = json.dumps(descriptors, indent=2)
    # json.dumps so the secret is correctly JS-string-escaped.
    token_json = json.dumps(token)

    return f"""\
// Auto-generated Omnigent tool bridge extension for Pi.
// Connects to the Omnigent TCP tool server on port {port}.
const net = require("net");

const TOOLS = {tools_json};
const BRIDGED = new Set(TOOLS.map((t) => t.name));
const PORT = {port};
const TOKEN = {token_json};

/** Send a tool call request over TCP and return the result. */
function callTool(toolName, args, callId) {{
  return new Promise((resolve) => {{
    // Idempotent settle: a tool call must resolve exactly once. Route every
    // resolve through finish() so a late "close" after a real "data" response
    // can't clobber the result, and a bare close with no data still resolves
    // (rather than hanging Pi's agent loop forever).
    let settled = false;
    const finish = (v) => {{ if (!settled) {{ settled = true; resolve(v); }} }};
    const errorResult = (text) => ({{
      content: [{{ type: "text", text: JSON.stringify({{ error: text }}) }}],
      isError: true
    }});
    const client = net.createConnection({{ port: PORT, host: "127.0.0.1" }}, () => {{
      const id = Math.random().toString(36).slice(2);
      const frame = {{ id, token: TOKEN, tool: toolName, args, call_id: callId }};
      const req = JSON.stringify(frame) + "\\n";
      let buf = "";
      client.on("data", (chunk) => {{
        buf += chunk.toString();
        const nl = buf.indexOf("\\n");
        if (nl !== -1) {{
          try {{
            const resp = JSON.parse(buf.slice(0, nl));
            client.end();
            if (resp.error) {{
              finish(errorResult(resp.error));
            }} else {{
              const text = typeof resp.result === "string"
                ? resp.result
                : JSON.stringify(resp.result);
              const isError = resp.result && (resp.result.error || resp.result.blocked);
              finish({{ content: [{{ type: "text", text }}], isError: !!isError }});
            }}
          }} catch (e) {{
            client.end();
            finish(errorResult(e.message));
          }}
        }}
      }});
      client.on("error", (err) => {{
        finish(errorResult(err.message));
      }});
      // A clean FIN with no bytes (e.g. the server failed to serialize the
      // result and closed) emits neither "data" nor "error"; without this
      // the promise would hang forever. finish() is a no-op if already settled.
      client.on("close", () => {{
        finish(errorResult("tool server closed connection without a response"));
      }});
      client.write(req);
    }});
    client.on("error", (err) => {{
      finish(errorResult(err.message));
    }});
  }});
}}

/**
 * Ask the Omnigent tool server for a TOOL_CALL policy verdict on a native
 * (non-bridged) Pi tool. Resolves to the verdict object {{ block, reason }}
 * or null. Fail-open (null) on any transport error: a wedged native tool
 * would break Pi worse than a missed gate, and bridged tools stay gated
 * server-side regardless.
 */
function evalNativePolicy(toolName, args) {{
  return new Promise((resolve) => {{
    const client = net.createConnection({{ port: PORT, host: "127.0.0.1" }}, () => {{
      const id = Math.random().toString(36).slice(2);
      const frame = {{ id, token: TOKEN, kind: "policy_eval", tool: toolName, args }};
      const req = JSON.stringify(frame) + "\\n";
      let buf = "";
      client.on("data", (chunk) => {{
        buf += chunk.toString();
        const nl = buf.indexOf("\\n");
        if (nl !== -1) {{
          client.end();
          try {{
            const resp = JSON.parse(buf.slice(0, nl));
            resolve(resp && resp.verdict ? resp.verdict : null);
          }} catch (e) {{
            resolve(null);
          }}
        }}
      }});
      client.on("error", () => resolve(null));
      client.write(req);
    }});
    client.on("error", () => resolve(null));
  }});
}}

module.exports = function(pi) {{
  // Gate native (non-bridged) tool calls through Omnigent policy. Pi's
  // native tools (e.g. ``read``, enabled for skill loading) run in-process
  // and never traverse the bridged /mcp path, so without this hook they
  // escape all guardrails. Bridged tools ARE evaluated server-side at /mcp,
  // so skip them here to avoid double-evaluation (and double ASK prompts).
  pi.on("tool_call", async (event) => {{
    if (!event || typeof event.toolName !== "string") return;
    if (BRIDGED.has(event.toolName)) return;
    const verdict = await evalNativePolicy(event.toolName, event.input || {{}});
    if (verdict && verdict.block) {{
      return {{ block: true, reason: verdict.reason || "blocked by Omnigent policy" }};
    }}
  }});

  for (const tool of TOOLS) {{
    // Pi passes tool.parameters directly to the LLM as JSON Schema, so we
    // can use the Omnigent schema as-is without TypeBox conversion.
    pi.registerTool({{
      name: tool.name,
      label: tool.name,
      description: tool.description,
      promptSnippet: tool.promptSnippet || tool.description,
      parameters: tool.parameters || {{ type: "object", properties: {{}} }},
      async execute(toolCallId, _params, _signal, _onUpdate, _ctx) {{
        return callTool(tool.name, _params, toolCallId);
      }},
    }});
  }}
}};
"""


def _history_window_extension(window: int, separator: str) -> str:
    """Limit each Pi context and expire prior turns from the first prompt individually."""
    return rf"""
const limit = {window};
const separator = {json.dumps(separator)};

module.exports = function(pi) {{
  pi.on("context", ({{ messages }}) => {{
    let first = -1;
    let turns = 0;
    for (let i = messages.length - 1; i >= 0; --i) {{
      if (messages[i].role !== "user") continue;
      first = i;
      if (++turns === limit) break;
    }}
    if (first < 0) return;
    const kept = messages.slice(first);
    const trimReplay = text => {{
      const parts = text.split(separator).slice(-(limit - turns + 1));
      if (parts.length === 1) return parts[0];
      const current = parts.pop();
      return parts.join("\n") + "\nCurrent request:\n" + current;
    }};
    const content = kept[0].content;
    kept[0] = {{
      ...kept[0],
      content: typeof content === "string" ? trimReplay(content) : content.map(block =>
        block.type === "text" ? {{ ...block, text: trimReplay(block.text) }} : block
      ),
    }};
    return {{ messages: kept }};
  }});
}};
"""


# ---------------------------------------------------------------------------
# Credential helpers (shared pattern with codex_executor / claude_sdk_executor)
# ---------------------------------------------------------------------------


def _find_pi_cli() -> str | None:
    """Find the ``pi`` CLI on PATH."""
    return shutil.which("pi")


# ---------------------------------------------------------------------------
# Databricks models.json generation
# ---------------------------------------------------------------------------

# Databricks exposes API styles at different URL paths. Live Unity Catalog
# model services populate each provider; MLflow metadata adds token limits.

# Prefix-matched env var names allowed into the Pi subprocess. Only
# known-safe categories pass: Pi's own config knobs, proxy settings,
# TLS trust overrides, Node.js runtime knobs (Pi is a Node CLI), and
# locale. Credential families (``DATABRICKS_*``, ``AWS_*``, LLM
# provider API keys, ...) deliberately do NOT match.
_PI_ENV_ALLOW_PREFIXES: tuple[str, ...] = (
    "PI_",
    "HTTP_",
    "HTTPS_",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_",
    "NODE_",
    "XDG_",
    "LANG",
    "LC_",
)

# Exact-matched env var names allowed into the Pi subprocess: the
# minimal set a POSIX CLI reasonably expects.
_PI_ENV_ALLOW_EXACT: frozenset[str] = frozenset(
    {
        "HOME",
        "PATH",
        "TERM",
        "TMPDIR",
        "TMP",
        "TEMP",
        "USER",
        "LOGNAME",
        "SHELL",
        "TZ",
        OMNIGENT_SESSION_ENV_VAR,  # "inside Omnigent" marker (CLAUDE_CODE/CODEX analog)
        EXECUTION_SOURCE_ENV_VAR,  # server-derived provenance, set per launch
    }
)
# Pi extensions read the Omnigent conversation id from this variable. It is
# set per spawn (never inherited), so it is not part of the allowlists above.
_PI_CONVERSATION_ID_ENV_VAR = "OMNIGENT_SESSION_ID"
_STREAM_READ_CHUNK_SIZE = 65536
# How long _PiRpcSession.close() waits for the Pi subprocess to exit on its own
# after SIGTERM before falling back to SIGKILL. The interrupt-slice budget in
# _executor_adapter must be >= this value so the slice never fires first and
# inject a CancelledError that bypasses the SIGKILL path.
_RPC_SESSION_CLOSE_REAP_TIMEOUT_S = 2.0

# Idle budget for one stdout read during a turn. Expiry alone never ends
# the turn (a long tool call may stay silent past it); only a real stdout
# EOF does. Module-level so tests can patch it.
_TURN_STDOUT_IDLE_TIMEOUT_S = 120.0

# Post-error drain budget: pi emits the run's ``agent_end`` right after an
# errored message, so only that gap is bounded tightly. Module-level so tests
# can patch it.
_TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S = 10.0

# CLI flags whose values are sensitive (e.g. the full system prompt) and must
# not be written to logs verbatim. The value following these flags is replaced
# with a length-only placeholder.
_REDACTED_ARGV_FLAGS = frozenset({"--append-system-prompt", "--system-prompt"})


def _redact_argv_for_log(args: Sequence[str]) -> list[str]:
    """
    Return a copy of ``args`` with sensitive flag values redacted for logging.

    The system prompt value (e.g. passed via ``--append-system-prompt``) is
    replaced with a ``[system prompt N chars]`` placeholder so it never leaks
    into debug logs. Two argv forms are handled:

    * the two-token form ``--append-system-prompt <value>`` (what the current
      spawn code emits), and
    * the equals-joined form ``--append-system-prompt=<value>`` (not emitted
      today, but redacted defensively in case a future refactor switches to it).

    All other tokens are preserved so the command remains useful for debugging.
    """
    redacted: list[str] = []
    redact_next = False
    for arg in args:
        if redact_next:
            redacted.append(f"[system prompt {len(arg)} chars]")
            redact_next = False
            continue
        if arg in _REDACTED_ARGV_FLAGS:
            # Two-token form: redact the following value token.
            redacted.append(arg)
            redact_next = True
            continue
        flag, sep, value = arg.partition("=")
        if sep and flag in _REDACTED_ARGV_FLAGS:
            # Equals-joined form: redact the inline value, keep the flag name.
            redacted.append(f"{flag}=[system prompt {len(value)} chars]")
            continue
        redacted.append(arg)
    return redacted


def _build_models_json(
    host: str,
    token: str,
    base_urls: dict[str, str] | None = None,
    model: str | None = None,
    catalog_models: Sequence[model_catalog.ModelEntry] = (),
    model_wire_apis: Mapping[str, frozenset[ModelWireAPI]] | None = None,
    openai_wire_api: str | None = None,
) -> _PiModelsConfig:
    # Pi's models.json mixes str/int/bool/list/dict across provider configs;
    """Build a Pi ``models.json`` with protocol-specific gateway providers.

    Each provider targets a different API gateway path and wire format so
    the correct protocol is used for each model family. Live catalog models
    populate Pi's picker; *model* additionally registers the resolved run
    model so an offline catalog or generic gateway still launches. Pi only
    accepts ``provider/<model>`` selectors whose id is registered there.

    :param host: Databricks workspace URL used for legacy profile-only
        defaults.
    :param token: Pi API-key configuration value (literal or ``!command``).
    :param base_urls: Optional provider base URLs keyed by model family,
        e.g. ``{"claude": "...", "openai": "..."}`` — from ucode state or
        a generic (OpenRouter/LiteLLM) provider entry.
    :param model: The resolved model id this run will select, e.g.
        ``"moonshotai/kimi-k2.6"``; registered (bare ``{"id": ...}``, the
        same shape ucode writes) under the provider
        :func:`_pi_provider_for_model` routes it to when absent from the
        catalog. ``None`` skips registration (Pi picks its default).
    :param catalog_models: Live Databricks model-service entries, optionally
        enriched with MLflow limits. Empty leaves only *model* registered.
    :param model_wire_apis: Databricks model ids mapped to catalog-reported
        wire surfaces. Missing GPT metadata defaults to Responses.
    :param openai_wire_api: Configured wire for a generic OpenAI-compatible
        provider. ``None`` defaults generic providers to Chat Completions.
    :returns: Pi ``models.json`` contents.
    """
    h = host.rstrip("/")
    serving_endpoints_url = f"{h}/serving-endpoints"
    codex_gateway_url = f"{h}/ai-gateway/codex/v1"
    mlflow_gateway_url = f"{h}/ai-gateway/mlflow/v1"
    raw_openai_base_url = (base_urls or {}).get("openai")
    is_databricks_openai_gateway = bool(
        raw_openai_base_url and _is_databricks_gateway_base_url(raw_openai_base_url)
    )
    # Databricks Codex URLs only accept Responses; Chat uses the workspace.
    if raw_openai_base_url and is_databricks_openai_gateway:
        openai_base_url = serving_endpoints_url
    else:
        openai_base_url = raw_openai_base_url or serving_endpoints_url
    # For non-Databricks providers (e.g. OpenAI API key, LiteLLM) the
    # /ai-gateway/* paths don't exist — use the generic base URL for all paths.
    is_generic_provider = bool(raw_openai_base_url and not is_databricks_openai_gateway)
    generic_openai_wire_api = openai_wire_api or CHAT_WIRE_API if is_generic_provider else None
    wire_catalog = model_wire_apis or {}
    if is_databricks_openai_gateway:
        assert raw_openai_base_url is not None
        codex_gateway_url = raw_openai_base_url
    elif is_generic_provider:
        codex_gateway_url = openai_base_url
        mlflow_gateway_url = openai_base_url
    raw_claude_base_url = (base_urls or {}).get("claude")
    claude_base_url = raw_claude_base_url or f"{h}/serving-endpoints/anthropic"
    # Only live Databricks Claude surfaces need the gateway compat below: a gateway
    # URL or a Databricks workspace's endpoint, set or defaulted. Generic vendors
    # keep Pi's defaults, as does the unused default entry of an openai-only provider.
    if raw_claude_base_url:
        is_databricks_claude = _is_databricks_gateway_base_url(
            raw_claude_base_url
        ) or is_databricks_anthropic_url(raw_claude_base_url)
    else:
        is_databricks_claude = not is_generic_provider
    _openai_responses_compat: _JsonObject = {
        "supportsDeveloperRole": False,
        "supportsStore": False,
        "supportsStrictMode": False,
    }
    provider_models: dict[str, list[_JsonObject]] = {
        "databricks-openai": [],
        "databricks": [],
        "databricks-anthropic": [],
        "databricks-mlflow": [],
        "databricks-completions": [],
    }
    for catalog_model in catalog_models:
        model_id = catalog_model.id
        if unsupported_in_pi(model_id.lower()):
            continue
        wire_apis = wire_catalog.get(model_id.lower(), catalog_model.metadata.wire_apis)
        provider_name = _pi_provider_for_model(model_id, wire_apis)
        registered_model = catalog_model
        if model is not None and model.lower() in databricks_model_aliases(model_id):
            registered_model = replace(catalog_model, id=model)
        # ``JsonObject`` is the open bag this builder assembles; a TypedDict is
        # not assignable to it (dict value types are invariant), so copy.
        model_entry: PiModelEntry = pi_model_json_entry(registered_model)
        if provider_name == "databricks-anthropic":
            model_entry = pi_model_with_thinking_defaults(model_entry)
        entry: _JsonObject = dict(model_entry)
        provider_models[provider_name].append(entry)
    config: _PiModelsConfig = {
        "providers": {
            # Models advertising Responses support use the Unity Gateway's Codex
            # surface, including tool-result chaining on subsequent turns.
            "databricks-openai": {
                "baseUrl": codex_gateway_url,
                "apiKey": token,
                "api": "openai-responses",
                "authHeader": True,
                "compat": _openai_responses_compat,
                "models": provider_models["databricks-openai"],
            },
            # Older GPT models → OpenAI Chat Completions at serving-endpoints.
            "databricks": {
                "baseUrl": openai_base_url,
                "apiKey": token,
                "api": "openai-completions",
                # Generic (non-Databricks) OpenAI-compatible gateways expect
                # ``Authorization: Bearer <token>``; the Databricks workspace
                # endpoint uses a different auth scheme so authHeader is omitted
                # on the native path.
                **({"authHeader": True} if is_generic_provider else {}),
                "compat": _openai_responses_compat,
                "models": provider_models["databricks"],
            },
            # Claude models → Anthropic Messages API.
            # ``authHeader`` sends ``Authorization: Bearer <token>`` instead
            # of the default Anthropic ``x-api-key`` header.
            "databricks-anthropic": {
                "baseUrl": claude_base_url,
                "apiKey": token,
                "api": "anthropic-messages",
                "authHeader": True,
                # The Databricks gateway rejects Pi's per-tool eager_input_streaming
                # field, so Pi sends the fine-grained tool streaming beta header instead.
                # As in native Pi, unlisted Claude models default to adaptive thinking;
                # model-level flags win.
                **(
                    {
                        "compat": {
                            "forceAdaptiveThinking": True,
                            "supportsEagerToolInputStreaming": False,
                        }
                    }
                    if is_databricks_claude
                    else {}
                ),
                "models": provider_models["databricks-anthropic"],
            },
            # system.ai.* models not needing Responses API (Gemini, Llama) → mlflow gateway.
            "databricks-mlflow": {
                "baseUrl": mlflow_gateway_url,
                "apiKey": token,
                "api": "openai-completions",
                "authHeader": True,
                "compat": {
                    "supportsDeveloperRole": False,
                    "supportsStore": False,
                    "supportsStrictMode": False,
                    "supportsUsageInStreaming": False,
                },
                "models": provider_models["databricks-mlflow"],
            },
            # Everything else (Llama, etc.) → same endpoint, same API
            "databricks-completions": {
                "baseUrl": openai_base_url,
                "apiKey": token,
                "api": "openai-completions",
                # Same rationale as the "databricks" entry above.
                **({"authHeader": True} if is_generic_provider else {}),
                "compat": {
                    "supportsDeveloperRole": False,
                    "supportsStore": False,
                    "supportsStrictMode": False,
                    # Gemini/Qwen/Llama/inkling models reject stream_options
                    # (which carries include_usage) with 400 "unknown field".
                    "supportsUsageInStreaming": False,
                },
                "models": provider_models["databricks-completions"],
            },
        },
    }
    if model is not None:
        # Explicit selections must launch even when picker compatibility
        # filtering hides the equivalent discovered entry.
        provider = config["providers"][
            _pi_provider_for_model(
                model,
                wire_catalog.get(model.lower()),
                generic_openai_wire_api=generic_openai_wire_api,
                only_family=_only_configured_family(base_urls),
            )
        ]
        if not any(entry.get("id") == model for entry in provider["models"]):
            # Declare image input: Pi's transformMessages drops every image
            # block ("model does not support images") unless the model entry
            # advertises it, so a dynamically-registered vision model would
            # silently lose its images (#515). We assert capability for ALL
            # dynamically-routed ids (no per-model vision metadata here): for a
            # genuinely text-only model this turns a silent image drop into a
            # provider-side 400 on image turns — a deliberate trade (loud error
            # over silent loss), since most current gateway models are
            # multimodal and text-only turns are unaffected.
            if any(
                url == provider["baseUrl"] and not _is_databricks_gateway_base_url(url)
                for url in (base_urls or {}).values()
            ):
                model_entry = pi_generic_model_json_entry(model)
            else:
                model_entry = {"id": model, "input": ["text", "image"]}
                if pi_model_is_reasoning(model) or (
                    provider["api"] == "anthropic-messages"
                    and model_catalog.model_family_token(model) == "claude"
                ):
                    model_entry["reasoning"] = True
            model_entry = pi_model_with_level_map(model_entry)
            if provider["api"] == "anthropic-messages":
                model_entry = pi_model_with_thinking_defaults(model_entry)
            entry = dict(model_entry)
            provider["models"] = [*provider["models"], entry]
    for provider_config in config["providers"].values():
        if _is_databricks_ai_gateway_url(provider_config["baseUrl"]):
            provider_config["headers"] = gateway_attribution_headers(
                PI_AGENT,
                via_ug=is_ug_route(provider_config["baseUrl"]),
                client_surface=harness_client_surface(),
            )
    return config


# Model-id fragments of completions-gateway models that stream their output on
# the ``reasoning_content`` channel (DeepSeek-R1, ...). Pi's openai-completions
# parser only consumes that channel when the model entry declares
# ``reasoning: true``; without it the stream carries no ``content`` and the
# turn dies with "Stream ended without finish_reason".
# Note: GLM, kimi, and inkling now route via Responses API (system.ai.* ids)
# so they no longer need this flag.
def _pi_needs_responses_api(
    model: str,
    wire_apis: frozenset[ModelWireAPI] | None = None,
) -> bool:
    """Return whether Pi should use the Databricks Responses surface.

    Catalog metadata is authoritative when available. The system-model family
    fallback remains for endpoints whose documented chat surface omits the
    finish reason Pi requires. Unknown GPT metadata fails toward Responses,
    which is the forward-compatible tool-capable surface.
    """
    lower = model.lower()
    if lower.startswith("system.ai.") and any(
        keyword in lower for keyword in SYSTEM_AI_RESPONSES_KEYWORDS
    ):
        return True
    if wire_apis is not None:
        return ModelWireAPI.OPENAI_RESPONSES in wire_apis
    return "gpt" in lower


def _is_databricks_gateway_base_url(base_url: str) -> bool:
    """Return whether a family base URL fronts a Databricks Unity Gateway.

    The one generic-provider vs. Databricks-gateway distinction this module
    makes: a workspace-hosted ``/ai-gateway/`` path or a canonical gateway
    host (:func:`_is_databricks_ai_gateway_url`). Shared by the openai-family
    wire selection and by :func:`_only_configured_family` so that model
    registration and the launch selector reach the same answer.

    :param base_url: A provider family's configured base URL.
    :returns: ``True`` for a Databricks gateway URL, ``False`` for a generic
        (OpenAI-compatible / Anthropic-compatible) vendor URL.
    """
    return "/ai-gateway/" in base_url or _is_databricks_ai_gateway_url(base_url)


def _only_configured_family(base_urls: Mapping[str, str] | None) -> str | None:
    """Return the lone family key when a generic provider configures exactly one.

    An empty URL counts as unconfigured — the reading
    :func:`_build_models_json` itself gives the dict — so a lone family with
    an empty URL is not "configured" and never pins routing.

    A lone *Databricks gateway* URL never pins either: one serialized family
    does not mean one served surface there. The cli-config path emits only
    the gateway's Anthropic surface (``{"claude": ".../ai-gateway/anthropic"}``)
    while the same workspace serves GPT / Gemini / OSS models on the sibling
    ``/ai-gateway/codex/v1``, ``/ai-gateway/mlflow/v1`` and
    ``/serving-endpoints`` surfaces :func:`_build_models_json` derives, so an
    explicit GPT override must keep its Responses routing.

    :param base_urls: Provider base URLs keyed by family (``"claude"`` /
        ``"openai"``), from ucode state or a provider entry.
    :returns: The single configured family of a generic provider, or
        ``None`` when both families (or neither) carry a URL or the lone URL
        is a Databricks gateway.
    """
    configured = {family: url for family, url in (base_urls or {}).items() if url}
    if len(configured) != 1:
        return None
    ((family, url),) = configured.items()
    if _is_databricks_gateway_base_url(url):
        return None
    return family


def _pi_provider_for_model(
    model: str,
    wire_apis: frozenset[ModelWireAPI] | None = None,
    *,
    generic_openai_wire_api: str | None = None,
    only_family: str | None = None,
) -> str:
    """Return the Pi provider name to use for a given Databricks model.

    :param model: Model id to route.
    :param wire_apis: Catalog-reported wire surfaces, when known.
    :param generic_openai_wire_api: Configured wire for a generic
        (non-Databricks) OpenAI-compatible provider.
    :param only_family: The lone family a *generic* provider entry
        configures, from :func:`_only_configured_family` (``None`` for a
        Databricks gateway, whose sibling surfaces are real). A one-family
        generic provider has no other real endpoint, so every
        dynamically-registered model routes to that family's surface
        regardless of name tokens; name heuristics would otherwise pick a
        provider whose base URL was fabricated for the Databricks workspace
        host and 404 at the vendor.
    """
    lower = model.lower()
    if "claude" in lower and only_family != "openai":
        return "databricks-anthropic"
    # A claude-only provider fronts non-Claude-named ids (e.g. moonshot
    # serving kimi) on its anthropic wire, so they route there too.
    if only_family == "claude":
        return "databricks-anthropic"
    if generic_openai_wire_api is not None:
        if generic_openai_wire_api == RESPONSES_WIRE_API:
            return "databricks-openai"
        return "databricks-completions"
    if lower.startswith("system.ai."):
        return (
            "databricks-openai"
            if _pi_needs_responses_api(model, wire_apis)
            else "databricks-mlflow"
        )
    if "gpt" in lower:
        return "databricks-openai" if _pi_needs_responses_api(model, wire_apis) else "databricks"
    return "databricks-completions"


def _databricks_model_wire_catalog(
    models: Sequence[model_catalog.ModelEntry],
) -> dict[str, frozenset[ModelWireAPI]]:
    """Index UC wire metadata by both system and serving-endpoint aliases."""
    catalog: dict[str, frozenset[ModelWireAPI]] = {}
    for model in models:
        for alias in databricks_model_aliases(model.id):
            catalog[alias] = model.metadata.wire_apis
    return catalog


async def _create_subprocess_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:  # type: ignore[explicit-any]
    """
    Indirection point for ``asyncio.create_subprocess_exec``.

    Exists so tests can stub subprocess creation without patching
    ``asyncio.create_subprocess_exec`` globally (patching
    ``omnigent.inner.pi_executor.asyncio.create_subprocess_exec``
    walks the dotted path into the real ``asyncio`` module singleton
    and leaks the mock into every other test in the process).

    :param args: Positional argv components forwarded to
        ``asyncio.create_subprocess_exec``.
    :param kwargs: Keyword args (``stdin``, ``stdout``, ``stderr``,
        ``env``, ``cwd``, ...) forwarded as-is.
    :returns: The spawned subprocess handle.
    """
    return await asyncio.create_subprocess_exec(*args, **kwargs)


def _conversation_id_from_config(config: ExecutorConfig | None) -> str | None:
    """Return the server conversation id the adapter put in ``config.extra``."""
    if config is None:
        return None
    raw = config.extra.get(CONVERSATION_ID_EXTRA_KEY)
    return raw if isinstance(raw, str) and raw else None


def _clean_pi_env(extra_allowed: Sequence[str] | None = None) -> dict[str, str]:
    """
    Build a filtered copy of ``os.environ`` for the Pi subprocess.

    Thin wrapper over :func:`omnigent.inner.agent_env.clean_agent_env`. The
    previous additive ``{**os.environ, **env}`` merge leaked every host secret
    — cloud tokens, API keys — into the Pi process, sandboxed or not.
    Credential families are deliberately not allowlisted: gateway runs
    authenticate through the generated ``models.json``, and a spec that
    legitimately needs a variable inside the Pi process opts in via
    ``os_env.sandbox.env_passthrough``.

    :param extra_allowed: Extra exact names to pass through, e.g. the spec's
        ``os_env.sandbox.env_passthrough`` entries. ``None`` means no extras.
    :returns: Filtered environment dict, ready to extend with the executor's
        own variables (``PI_CODING_AGENT_DIR``, ...).
    """
    return clean_agent_env(
        allow_prefixes=_PI_ENV_ALLOW_PREFIXES,
        allow_exact=_PI_ENV_ALLOW_EXACT,
        # Reserved: only the executor's per-spawn trusted value may reach Pi, even when
        # a spec or operator passthrough list names this variable.
        deny_exact=(_PI_CONVERSATION_ID_ENV_VAR,),
        extra_allowed=extra_allowed or (),
    )


# ---------------------------------------------------------------------------
# Pi RPC subprocess wrapper
# ---------------------------------------------------------------------------


@dataclass
class _PiRpcSession:
    """Manages a single Pi subprocess in RPC mode."""

    process: asyncio.subprocess.Process | None = None
    _read_task: Task[None] | None = None
    _stderr_task: Task[None] | None = None
    # Non-optional: initialized eagerly so the reader/writer paths don't
    # need to None-narrow on every access. ``None`` sentinel values are
    # pushed onto the queue to signal EOF to ``read_line``.
    _line_queue: Queue[str | None] = field(default_factory=Queue)
    _stderr_lines: list[str] = field(default_factory=list)
    _tmp_dir: str | None = None

    async def start(
        self,
        pi_path: str,
        *,
        env: dict[str, str],
        cwd: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        system_prompt_mode: str = "append",
        thinking: str | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        """
        Spawn the Pi subprocess in RPC mode and start the I/O readers.

        :param pi_path: Path to spawn — the ``pi`` binary or the
            sandbox launcher script wrapping it.
        :param env: The COMPLETE subprocess environment. Deliberately
            not merged with ``os.environ`` — the caller builds it from
            the :func:`_clean_pi_env` allowlist so host/server secrets
            (e.g. ``DATABRICKS_TOKEN``) never leak into the (possibly
            sandboxed) Pi process.
        :param cwd: Working directory for the subprocess, or ``None``
            to inherit the parent's.
        :param model: Pi model selector, e.g.
            ``"databricks-anthropic/gateway-model-id"``.
            ``None`` lets Pi pick its default.
        :param system_prompt: Omnigent's composed instructions. ``None`` skips
            injection in append mode; replace mode requires non-empty text.
        :param system_prompt_mode: Append instructions to Pi's base prompt,
            or replace it using ``--system-prompt``.
        :param thinking: Pi thinking level in Pi's own vocabulary
            (``off``/``minimal``/.../``max``), passed as ``--thinking``.
            ``None`` omits the flag so Pi's model default applies.
        :param extra_args: Extra CLI tokens (``--extension``,
            ``--tools``, ...). ``None`` appends nothing.
        """
        args = [pi_path, "--mode", "rpc", "--no-session"]
        if model:
            pi_coding_agent_dir = env.get("PI_CODING_AGENT_DIR")
            args.extend(
                [
                    "--model",
                    f"databricks/{model}"
                    if pi_coding_agent_dir is not None and "databricks" in pi_coding_agent_dir
                    else model,
                ]
            )
        if thinking:
            args.extend(["--thinking", thinking])
        args.extend(pi_prompt_args(system_prompt, system_prompt_mode))
        if extra_args:
            args.extend(extra_args)

        logger.debug("PiExecutor: spawning %s", " ".join(_redact_argv_for_log(args)))
        self.process = await _create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
        )
        self._read_task = asyncio.create_task(self._reader())
        self._stderr_task = asyncio.create_task(self._stderr_reader())

    async def _reader(self) -> None:
        """Background task: read lines from Pi stdout and enqueue them."""
        assert self.process is not None and self.process.stdout is not None
        try:
            async for raw_line in self._iter_stream_lines(self.process.stdout):
                line = raw_line.decode("utf-8", errors="replace").rstrip("\n\r")
                if line:
                    self._line_queue.put_nowait(line)
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 — reader loop logs and exits on any unexpected error
            logger.debug("PiExecutor reader error: %s", exc)
        finally:
            self._line_queue.put_nowait(None)

    async def _stderr_reader(self) -> None:
        """Drain stderr in the background."""
        if self.process is None or self.process.stderr is None:
            return
        try:
            async for raw_line in self._iter_stream_lines(self.process.stderr):
                text = raw_line.decode("utf-8", errors="replace").rstrip("\n\r")
                if text:
                    logger.debug("pi stderr: %s", text)
                    if len(self._stderr_lines) < 50:
                        self._stderr_lines.append(text)
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — stderr drainer is best-effort; never crashes
            pass

    @staticmethod
    async def _iter_stream_chunks(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        while True:
            chunk = await stream.read(_STREAM_READ_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk

    @staticmethod
    async def _iter_stream_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        buffer = bytearray()
        async for chunk in _PiRpcSession._iter_stream_chunks(stream):
            buffer.extend(chunk)
            while True:
                newline_index = buffer.find(b"\n")
                if newline_index < 0:
                    break
                line = bytes(buffer[: newline_index + 1])
                del buffer[: newline_index + 1]
                yield line
        if buffer:
            yield bytes(buffer)

    async def send_command(self, command: CodexEvent) -> None:
        """Send a JSONL command to Pi's stdin."""
        if self.process is None or self.process.stdin is None:
            raise RuntimeError("Pi process not running")
        line = json.dumps(command, separators=(",", ":")) + "\n"
        self.process.stdin.write(line.encode("utf-8"))
        await self.process.stdin.drain()

    async def request(
        self,
        command: CodexEvent,
        expected: str,
        *,
        timeout: float = 15.0,
    ) -> CodexEvent | None:
        """Send *command* and return its ``response`` line's payload.

        Only safe between turns: lines that arrive before the response are
        re-queued in order, but a caller reading them concurrently would race.

        :param command: The RPC command to send; must carry an ``id``.
        :param expected: The ``command`` value the response must name.
        :returns: The response event, or ``None`` on EOF/timeout/failure.
        """
        await self.send_command(command)
        deferred: list[str] = []
        result: CodexEvent | None = None
        try:
            while True:
                line = await self.read_line(timeout=timeout)
                if line is None:
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(event, dict)
                    and event.get("type") == "response"
                    and event.get("command") == expected
                ):
                    result = event if event.get("success", True) else None
                    break
                deferred.append(line)
        finally:
            for line in deferred:
                self._line_queue.put_nowait(line)
        return result

    async def read_line(self, timeout: float = _TURN_STDOUT_IDLE_TIMEOUT_S) -> str | None:
        """Read the next JSONL line from Pi's stdout.

        Returns ``None`` on EOF **or** timeout; callers that must tell
        the two apart check :meth:`stdout_at_eof`.
        """
        try:
            return await asyncio.wait_for(self._line_queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    def stdout_at_eof(self) -> bool:
        """Whether Pi's stdout is exhausted (process exited / pipe closed).

        The background reader runs until EOF and pushes the ``None``
        sentinel from its ``finally``, so a finished (or never-started)
        reader means no further stdout lines can arrive, while a live
        reader means a ``read_line`` ``None`` was only an idle timeout.
        Also requires an empty queue so already-buffered lines are
        drained before the stream is declared exhausted.
        """
        return (self._read_task is None or self._read_task.done()) and self._line_queue.empty()

    async def close(self) -> None:
        for task in (self._read_task, self._stderr_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._read_task = None
        self._stderr_task = None
        if self.process is not None:
            with contextlib.suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(
                    self.process.wait(), timeout=_RPC_SESSION_CLOSE_REAP_TIMEOUT_S
                )
            except (TimeoutError, ProcessLookupError, RuntimeError):
                # RuntimeError can happen when the subprocess was created on a
                # different event loop (e.g. test fixtures that call close() in
                # a fresh loop).  Fall back to synchronous kill.
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()
            close_subprocess_transport(self.process)
            self.process = None
        if self._tmp_dir is not None:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None


# ---------------------------------------------------------------------------
# PiExecutor
# ---------------------------------------------------------------------------


@dataclass
class _PiSessionState:
    rpc: _PiRpcSession | None = None
    system_prompt: str | None = None
    model: str | None = None
    # Thinking level (Pi vocabulary) this process is known to be running at,
    # so an unchanged effort costs no RPC and a changed one is applied live.
    applied_thinking: str | None = None
    _has_sent_prompt: bool = False
    # Set once the current prompt has been aborted; cleared once Pi accepts the next prompt.
    abort_requested: bool = False


@dataclass(frozen=True)
class BlockedCheck:
    """Result of inspecting a Pi tool result for a policy-blocked payload.

    :param blocked: ``True`` when the result is (or wraps) a
        ``{"blocked": true, "reason": "..."}`` dict.
    :param reason: The human-readable block reason when ``blocked`` is
        ``True``; an empty string otherwise.
    """

    blocked: bool
    reason: str


@dataclass(frozen=True)
class PiSubprocessConfig:
    """Materialized environment + CLI args for a Pi subprocess.

    :param env: The complete environment for the Pi process — the
        :func:`_clean_pi_env` allowlist base, plus
        ``PI_CODING_AGENT_DIR`` when Databricks model routing is in use.
    :param tmp_dir: Temp directory that owns any ``models.json`` /
        ``omnigent_tools.js`` files generated for this subprocess.  The
        caller is responsible for cleaning it up on shutdown.
    :param extra_args: Extra CLI arguments to append to the Pi invocation,
        e.g. ``["--extension", ".../omnigent_tools.js"]``.
    """

    env: dict[str, str]
    tmp_dir: str
    extra_args: list[str]


def _extract_text(msg: Message) -> str:
    """
    Extract text content from a message dict.

    :param msg: A conversation message dict.
    :returns: Plain text content of the message.
    """
    content = msg.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
        return " ".join(parts)
    return str(content)


def _extract_latest_user_content(
    messages: list[Message],
) -> str | list[_JsonObject]:
    """
    Extract the latest user message content.

    Returns a plain string for text-only messages. When the
    message carries multimodal content blocks, returns the
    block list so the caller can pass structured input to Pi.

    :param messages: Conversation history.
    :returns: A string prompt or a list of content block dicts.
    """
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content")
            if content is None:
                return ""
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return cast(list[_JsonObject], content)
            return str(content)
    return ""


# Pi's own framing for a compaction summary in model context (core/messages.js).
_PI_COMPACTION_SUMMARY_PREFIX = (
    "The conversation history before this point was compacted into the following "
    "summary:\n\n<summary>\n"
)
_PI_COMPACTION_SUMMARY_SUFFIX = "\n</summary>"


def _pi_compacted_history(pi_messages: list[JsonValue]) -> CompactedMessages:
    """
    Convert Pi's post-compaction context into Omnigent replay messages.

    The current turn's text up to its last tool result is persisted before
    the compaction item, so it is kept. The reply after that result is
    persisted after the item, so it is left out. Tool calls and results are
    dropped because Pi replay carries text only.

    :param pi_messages: ``get_messages`` data from Pi after compaction.
    :returns: Text messages for the runner's compaction item.
    """
    messages = [m for m in pi_messages if isinstance(m, dict)]
    last_prompt = max(
        (index for index, m in enumerate(messages) if m.get("role") == "user"),
        default=-1,
    )
    persisted_end = max(
        (
            index
            for index, m in enumerate(messages)
            if index > last_prompt and m.get("role") == "toolResult"
        ),
        default=last_prompt,
    )
    history: CompactedMessages = []
    for message in messages[: persisted_end + 1]:
        role = message.get("role")
        if role == "compactionSummary":
            summary = message.get("summary")
            text = (
                _PI_COMPACTION_SUMMARY_PREFIX + summary + _PI_COMPACTION_SUMMARY_SUFFIX
                if isinstance(summary, str)
                else ""
            )
            history_role, block_type = "user", "input_text"
        elif role in ("user", "custom"):
            text = _extract_text(message)
            history_role, block_type = "user", "input_text"
        elif role == "assistant":
            text = _extract_text(message)
            history_role, block_type = "assistant", "output_text"
        else:
            continue
        if text:
            history.append(
                {
                    "type": "message",
                    "role": history_role,
                    "content": [{"type": block_type, "text": text}],
                }
            )
    return history


def _split_pi_prompt(blocks: list[_JsonObject]) -> tuple[str, list[dict[str, str]]]:
    """Split content blocks into Pi's prompt ``message`` text and ``images``.

    Pi's RPC ``prompt`` command carries text in ``message`` and images in a
    native ``images`` field (``ImageContent = {type, data, mimeType}``), which
    the ``openai-completions`` provider converts to ``image_url`` blocks.
    JSON-encoding the blocks into ``message`` instead (the previous behavior)
    makes Pi forward the image data URI as literal text, so the model never
    sees the image (#515).

    :param blocks: Responses-API content block dicts. ``input_text`` →
        message text; ``input_image`` → Pi ``images``; ``input_file`` (a
        resolved attachment data URI) → its text payload is decoded into the
        message for text-like MIME types and skipped (with a warning) for
        binary ones, mirroring the Codex harness — Pi has no native file
        channel, but a text file's content is still useful inline, and the
        old ``json.dumps(prompt)`` path surfaced it as text, so neither a
        silent drop nor a hard failure is the right default here. A genuinely
        unknown block type raises ``ValueError`` (→ ``ExecutorError`` in
        ``run_turn``) so a new shape fails loudly rather than vanishing.
    :returns: ``(message, images)`` — joined text and a list of Pi
        ``ImageContent`` dicts.
    :raises ValueError: On a malformed ``input_image`` or an unhandled
        block type.
    """
    text_parts: list[str] = []
    images: list[dict[str, str]] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type in ("input_text", "output_text", "text"):
            text_parts.append(str(block.get("text") or ""))
        elif block_type == "input_image":
            image_url = block.get("image_url")
            if not isinstance(image_url, str) or not image_url.startswith("data:"):
                raise ValueError(
                    "input_image 'image_url' must be an inline data URI "
                    "('data:<mime>;base64,...'); Pi forwards images inline and "
                    "cannot fetch external URLs or resolve file references "
                    f"(got {str(image_url)[:48]!r})."
                )
            parsed = parse_data_uri(image_url)
            images.append(
                {"type": "image", "data": parsed.base64_payload, "mimeType": parsed.mime_type}
            )
        elif block_type == "input_file":
            # Pi has no file channel, so inline text-like files into the
            # message (the model can still reason about them) and skip binary
            # ones. Matches codex_executor's input_file fallback.
            file_data = block.get("file_data") or ""
            if isinstance(file_data, str) and file_data.startswith("data:"):
                parsed = parse_data_uri(file_data)
                if not parsed.mime_type.startswith("text/"):
                    logger.warning(
                        "Pi harness: skipping non-text input_file (%s) — Pi "
                        "cannot consume binary attachments inline.",
                        parsed.mime_type,
                    )
                    continue
                try:
                    decoded = base64.b64decode(parsed.base64_payload).decode("utf-8", "replace")
                except ValueError as exc:  # binascii.Error subclasses ValueError
                    raise ValueError(
                        f"input_file has an undecodable base64 payload: {exc}"
                    ) from exc
                text_parts.append(decoded)
            elif isinstance(file_data, str) and file_data:
                # Already-inline text (no data: wrapper).
                text_parts.append(file_data)
        else:
            raise ValueError(
                f"Unsupported content block type {block_type!r} for the Pi "
                "harness: only 'input_text', 'input_image', and 'input_file' "
                "blocks can be forwarded. Dropping it silently would lose the "
                "attachment, so the turn fails loudly instead."
            )
    return "\n".join(text_parts), images


def _pi_replay_prefix(messages: list[Message], window: int, separator: str) -> str:
    """Separate earlier turns so the context hook can remove them one at a time."""
    starts = [i for i, msg in enumerate(messages) if msg.get("role") == "user"][-window:]
    turns = []
    for start, end in itertools.pairwise(starts):
        lines = ["Earlier turn:"]
        for message in messages[start:end]:
            lines.append(f"{message.get('role')}: {_extract_text(message)}")
        turns.append("\n".join(lines))
    return separator.join([*turns, ""])


def _build_pi_prompt(
    messages: list[Message],
    *,
    is_first_turn: bool,
    after_interrupt: bool = False,
    history_window_turns: int = 0,
    replay_separator: str = "",
) -> str | list[_JsonObject]:
    """
    Build the prompt to send to Pi.

    The first prompt includes prior history up to the configured limit.
    Later prompts include the latest user message and any pending interruption marker.

    :param messages: Omnigent conversation history for the
        turn.
    :param is_first_turn: ``True`` for the first turn of a new Pi process.
    :param after_interrupt: ``True`` when the process's previous
        prompt was aborted and no prompt has followed.
    :param history_window_turns: Maximum user turns per call. Zero keeps all turns.
    :param replay_separator: The context hook uses this delimiter to identify prior turns.
    :returns: A string prompt or a list of content block dicts.
    """
    if is_first_turn and history_window_turns:
        latest = _extract_latest_user_content(messages)
        prefix = _pi_replay_prefix(messages, history_window_turns, replay_separator)
        if not prefix:
            return latest
        if isinstance(latest, list):
            return [{"type": "input_text", "text": prefix}, *latest]
        return prefix + latest

    user_messages = [m for m in messages if m.get("role") == "user"]

    if is_first_turn and len(messages) > 1 and len(user_messages) > 1:
        lines = ["Conversation so far:"]
        for msg in messages:
            role = str(msg.get("role") or "user").replace("_", " ")
            text = _extract_text(msg)
            lines.append(f"{role}: {text}")
        lines.append("")
        lines.append(
            "Respond to the latest user message, using the conversation above as context."
        )
        return "\n".join(lines)

    latest_user_content = _extract_latest_user_content(messages)
    marker = pending_interruption_marker(messages) if after_interrupt else None
    if marker is None:
        return latest_user_content
    if isinstance(latest_user_content, list):
        return [{"type": "input_text", "text": marker}, *latest_user_content]
    return f"{marker}\n\n{latest_user_content}"


@dataclass(frozen=True)
class SandboxedPiCli:
    """Result of wrapping the Pi CLI in a sandbox.

    :param launch_path: The path the executor should actually spawn.  Either
        the original ``pi_path`` (sandbox skipped) or a generated wrapper
        script that applies the sandbox before exec-ing Pi.
    :param sandboxed: ``True`` when the wrapper script is active.
    """

    launch_path: str
    sandboxed: bool


def _try_sandbox_pi(
    pi_path: str,
    os_env: OSEnvSpec | None,
    cwd: str | None,
    spawn_env_names: Sequence[str] | None = None,
    extra_read_roots: Sequence[pathlib.Path] | None = None,
) -> SandboxedPiCli:
    """Wrap the Pi CLI in a sandbox if ``os_env`` requests it.

    :param pi_path: Path to the resolved ``pi`` binary.
    :param os_env: The agent's ``os_env`` spec.  ``None`` or a ``"none"``
        sandbox skips wrapping.
    :param cwd: Working directory the sandbox should consider the root.
    :param spawn_env_names: Env-var names the executor deliberately
        passes in the Pi subprocess env (the :func:`_clean_pi_env`
        keys plus per-spawn extras like ``PI_CODING_AGENT_DIR``).
        Baked into the launcher policy so :func:`run_launcher` prunes
        anything else its environment picks up — defense in depth
        against host-env leakage into the sandbox. ``None`` skips the
        prune.
    :param extra_read_roots: Directories granted read-only alongside Pi's
        own installation, e.g. the bundle resource directories passed to
        Pi via ``--skill`` / ``--extension``.
    """
    if os_env is None:
        return SandboxedPiCli(launch_path=pi_path, sandboxed=False)
    with harness_sandbox_preparation():
        resolved_cwd = pathlib.Path(cwd or os.getcwd()).resolve(strict=False)
        validate_harness_sandbox(os_env, "Pi", cwd=resolved_cwd)
        sandbox_spec = os_env.sandbox or OSEnvSandboxSpec()
        if sandbox_spec.type == "none":
            return SandboxedPiCli(launch_path=pi_path, sandboxed=False)
        from .sandbox import (
            create_exec_launcher,
            resolve_sandbox,
            with_additional_read_roots,
            with_additional_write_roots,
            with_spawn_env_allowlist,
        )

        sandbox = resolve_sandbox(os_env, resolved_cwd)
        if not sandbox.active:
            raise OSError("Pi requires an active sandbox for the requested policy")
        # Bundled and legacy CLIs both need their sibling npm dependencies.
        executable = pathlib.Path(pi_path).resolve()
        pi_dir = next(
            (parent for parent in executable.parents if parent.name == "node_modules"),
            executable.parent,
        )
        sandbox = with_additional_read_roots(sandbox, [pi_dir, *(extra_read_roots or ())])
        home_pi = pathlib.Path(os.path.expanduser("~/.pi"))
        sandbox = with_additional_write_roots(sandbox, [home_pi])
        sandbox = with_spawn_env_allowlist(sandbox, spawn_env_names)
        # npm's .bin symlink can be hidden by the sandbox's dotfile mask.
        launcher = create_exec_launcher(str(executable), sandbox, cwd=str(resolved_cwd))
        return SandboxedPiCli(launch_path=launcher, sandboxed=True)


def _resolve_pi_skill_args(
    skills_filter: str | list[str],
    bundle_dir: pathlib.Path | None,
) -> list[str]:
    """
    Translate ``skills_filter`` into Pi CLI args.

    Pi exposes two skill knobs at the CLI: ``--no-skills`` (suppress
    auto-discovery + loading) and ``--skill <path>`` (explicitly load
    a skill directory; repeatable). This helper composes them based
    on the spec's ``skills_filter``:

    - ``"all"`` → emit ``--skill <path>`` for every bundled skill so
      the agent definitely sees them, AND let Pi's auto-discovery
      run (no ``--no-skills``) so any host-installed skills also
      surface.
    - ``"none"`` → ``["--no-skills"]``. Pi's auto-discovery is
      suppressed and no explicit skills are loaded.
    - ``list[str]`` → ``["--no-skills"]`` (suppress auto-discovery)
      plus one ``--skill <path>`` per named bundle skill that
      exists. Names not present in the bundle are silently skipped
      — matches the SDK convention where a missing skill is no-op,
      not an error.

    Pi's ``--skill`` flag accepts a directory path, not a name, so
    the resolver looks up named skills under ``<bundle>/skills/`` and
    Pi's own project layout ``<bundle>/.pi/skills/`` (``skills/`` wins
    when both ship the same name). Pi would discover ``.pi/skills``
    itself, but only relative to its cwd — the session workspace, not
    the bundle — so bundled skills always need the explicit flag.
    Host-installed Pi skills aren't accessible by name without
    knowing Pi's internal extension layout, so the named-list mode
    only resolves bundle skills.

    :param skills_filter: ``"all"`` / ``"none"`` / list of skill
        names from the spec.
    :param bundle_dir: The agent bundle's extracted on-disk path
        (e.g. ``loaded.workdir``). ``None`` when no bundle is
        available — the resolver returns no ``--skill`` flags
        regardless of filter, and only the ``--no-skills`` flag for
        ``"none"``/list cases.
    :returns: A list of CLI tokens to extend ``self._extra_args``
        with. Empty for ``"all"`` when there are no bundle skills.
    """
    bundle_skills: dict[str, pathlib.Path] = {}
    if bundle_dir is not None:
        for skills_root in (bundle_dir / "skills", bundle_dir / ".pi" / "skills"):
            if not skills_root.is_dir():
                continue
            for child in sorted(skills_root.iterdir()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    bundle_skills.setdefault(child.name, child)

    if skills_filter == "all":
        # Pi auto-discovers host skills; we explicitly add bundled
        # ones so the agent definitely sees them regardless of cwd.
        args: list[str] = []
        for path in bundle_skills.values():
            args.extend(["--skill", str(path)])
        return args
    if skills_filter == "none":
        # ``--no-skills`` suppresses Pi's discovery walk AND loading.
        # No ``--skill`` flags either — explicit paths would override
        # ``--no-skills`` (Pi loads what's explicitly named).
        return ["--no-skills"]
    if isinstance(skills_filter, list):
        args = ["--no-skills"]
        for name in skills_filter:
            if name in bundle_skills:
                args.extend(["--skill", str(bundle_skills[name])])
        return args
    # Unknown shape — fall back to Pi's defaults (auto-discovery on,
    # no explicit skills). The harness wrap's resolver should
    # have validated upstream, so this branch is belt-and-suspenders.
    return []


def _pi_extension_dir_entries(ext_dir: pathlib.Path) -> list[pathlib.Path]:
    """Resolve one extension directory to its entry-point file(s)."""
    manifest_path = ext_dir / "package.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning(
                "PiExecutor: could not read extension manifest %s: %s", manifest_path, exc
            )
            manifest = None
        pi_field = manifest.get("pi") if isinstance(manifest, dict) else None
        raw_entries = pi_field.get("extensions") if isinstance(pi_field, dict) else None
        if isinstance(raw_entries, list):
            root = ext_dir.resolve()
            entries: list[pathlib.Path] = []
            for entry in raw_entries:
                candidate = (ext_dir / entry).resolve() if isinstance(entry, str) else None
                if (
                    candidate is not None
                    and candidate.is_file()
                    and candidate.is_relative_to(root)
                ):
                    entries.append(ext_dir / entry)
                else:
                    logger.warning(
                        "PiExecutor: skipping manifest extension entry %r in %s "
                        "(not a file inside the extension dir)",
                        entry,
                        manifest_path,
                    )
            if entries:
                return entries
    for name in ("index.ts", "index.js"):
        entry = ext_dir / name
        if entry.is_file():
            return [entry]
    return []


def _resolve_pi_bundle_extension_entries(extensions_dir: pathlib.Path) -> list[pathlib.Path]:
    """Discover extension entry files under a bundle's ``.pi/extensions``."""
    root_entries = _pi_extension_dir_entries(extensions_dir)
    if root_entries:
        return root_entries
    entries: list[pathlib.Path] = []
    try:
        children = sorted(extensions_dir.iterdir())
    except OSError as exc:
        logger.warning(
            "PiExecutor: could not list bundle extensions dir %s: %s", extensions_dir, exc
        )
        return entries
    for child in children:
        if child.name.startswith(".") or child.name == "node_modules":
            continue
        if child.is_file() and child.suffix in (".ts", ".js"):
            entries.append(child)
        elif child.is_dir():
            entries.extend(_pi_extension_dir_entries(child))
    return entries


def _resolve_pi_bundle_extension_args(bundle_dir: pathlib.Path | None) -> list[str]:
    """Pass bundled extension entry files explicitly; Pi's cwd is the workspace."""
    if bundle_dir is None:
        return []
    extensions_dir = bundle_dir / ".pi" / "extensions"
    if not extensions_dir.is_dir():
        return []
    args: list[str] = []
    for entry in _resolve_pi_bundle_extension_entries(extensions_dir):
        args.extend(["--extension", str(entry)])
    return args


def _pi_bundle_resource_roots(
    bundle_dir: pathlib.Path | None, args: Sequence[str]
) -> list[pathlib.Path]:
    """Grant selected resource roots; sandbox tmpfs hides extracted bundles.

    Granting only the bundle root would leave .pi hidden by the dotfile mask.
    """
    if bundle_dir is None:
        return []
    passed = {
        pathlib.Path(value)
        for flag, value in itertools.pairwise(args)
        if flag in ("--skill", "--extension")
    }
    roots = (
        bundle_dir / "skills",
        bundle_dir / ".pi" / "skills",
        bundle_dir / ".pi" / "extensions",
    )
    return [root for root in roots if any(path.is_relative_to(root) for path in passed)]


def _squash_ws(text: str) -> str:
    return " ".join(text.split())


def _read_pi_bundle_context(bundle_dir: pathlib.Path | None) -> str | None:
    """Read the first readable bundle context file in Pi's precedence order."""
    if bundle_dir is None:
        return None
    for candidate in PI_CONTEXT_FILE_NAMES:
        context_file = bundle_dir / candidate
        if not context_file.is_file():
            continue
        try:
            content = context_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            logger.warning(
                "PiExecutor: could not read bundle context file %s: %s", context_file, exc
            )
            continue
        return content or None
    return None


def _extract_pi_turn_usage(
    message: object,
    fallback_model: str | None,
) -> _PiMessageUsage | None:
    """Map a Pi assistant message's ``usage`` object onto the wire shape
    that :class:`TurnComplete` consumes, so pi sub-agent cost is priced
    the same way as ``claude-sdk`` and ``codex`` turns.

    Pi (``@earendil-works/pi-coding-agent``) forwards assistant messages
    whose ``usage`` dict carries ``input`` / ``output`` / ``cacheRead`` /
    ``cacheWrite`` / ``totalTokens`` token counts, and the message itself
    carries the resolved ``model``. This translates those into omnigent's
    usage schema (see :class:`omnigent.inner.executor.TurnComplete`).

    :param message: A pi message dict (e.g. ``event["message"]`` from a
        ``message_end`` event, or an entry from ``event["messages"]`` on
        ``agent_end``). Defensive against non-dict shapes.
    :param fallback_model: The executor's configured model, used for
        cost pricing when the assistant message omits ``model``.
    :returns: The mapped usage dict, or ``None`` when ``message`` is not
        an assistant message carrying a ``usage`` dict — callers leave
        ``TurnComplete.usage`` as ``None`` in that case.
    """
    if not isinstance(message, dict):
        return None
    if message.get("role") != "assistant":
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    raw_model = message.get("model")
    model = raw_model if isinstance(raw_model, str) and raw_model else fallback_model
    return {
        "input_tokens": int(usage.get("input") or 0),
        "output_tokens": int(usage.get("output") or 0),
        "total_tokens": int(usage.get("totalTokens") or 0),
        "cache_read_input_tokens": int(usage.get("cacheRead") or 0),
        "cache_creation_input_tokens": int(usage.get("cacheWrite") or 0),
        "model": model,
    }


def _aggregate_pi_turn_usage(
    message_usages: list[_PiMessageUsage],
    fallback_model: str | None,
) -> _PiTurnUsage | None:
    """Aggregate per-message Pi usage into one turn-level usage dict.

    A single Omnigent turn drives Pi's full agent loop, which may make
    several LLM calls (one assistant message per iteration of a tool-use
    loop), each forwarded as its own ``message_end``. Mirrors the
    openai-agents executor's billing/context split (see
    ``openai_agents_sdk_executor``): token counts are SUMMED across those
    calls because each call is billed for the full input it sends, while
    ``context_tokens`` reflects only the LAST call's total — the proxy for
    how full the context window is going into the next request (summing
    inputs would double-count the re-sent history).

    :param message_usages: Per-message usage dicts from
        :func:`_extract_pi_turn_usage`, in arrival order. Empty when pi
        reported no usage for the turn.
    :param fallback_model: The executor's configured model id, used only
        when no captured message carried a ``model``,
        e.g. ``"gateway-model-id"``.
    :returns: A turn-level usage dict for ``TurnComplete.usage`` carrying
        summed ``input_tokens`` / ``output_tokens`` / ``total_tokens`` /
        ``cache_read_input_tokens`` / ``cache_creation_input_tokens``, a
        last-call ``context_tokens``, and the pricing ``model``; or
        ``None`` when no usable usage was captured.
    """
    if not message_usages:
        return None
    input_tokens = sum(u["input_tokens"] for u in message_usages)
    output_tokens = sum(u["output_tokens"] for u in message_usages)
    total_tokens = sum(u["total_tokens"] for u in message_usages)
    cache_read = sum(u["cache_read_input_tokens"] for u in message_usages)
    cache_write = sum(u["cache_creation_input_tokens"] for u in message_usages)
    # No countable tokens means pi reported empty usage objects — treat as
    # "no usage" so the server leaves the session unpriced rather than
    # recording a $0.00 turn.
    if not (input_tokens or output_tokens):
        return None
    last = message_usages[-1]
    # context_tokens = the LAST call's total context (the proxy for
    # next-request context fill); recompute from components when the
    # provider omitted ``totalTokens``.
    context_tokens = last["total_tokens"] or (
        last["input_tokens"]
        + last["output_tokens"]
        + last["cache_read_input_tokens"]
        + last["cache_creation_input_tokens"]
    )
    # _extract_pi_turn_usage already applied the per-message
    # message-model-else-fallback precedence, so the last entry's model is
    # the authoritative one to price the turn with.
    model = last["model"] if last["model"] else fallback_model
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens or (input_tokens + output_tokens),
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
        "context_tokens": context_tokens,
        "model": model,
    }


def _pi_thinking_from_config(config: ExecutorConfig | None) -> str | None:
    """Resolve the per-turn ``--thinking``/RPC level from a turn's config.

    Canonical omnigent efforts (:data:`PI_EFFORTS`) are translated to Pi's
    vocabulary; a clear value (``default``/``off``/``reset``) resolves to
    ``None``, which leaves a live session at its current level and omits
    ``--thinking`` on the next spawn so Pi's model default applies.

    :param config: The turn's executor config, or ``None``.
    :returns: A Pi thinking level, or ``None`` when no effort is requested.
    :raises ValueError: If the requested effort is not one Pi supports.
    """
    cfg = config or ExecutorConfig()
    raw = cfg.extra.get("reasoning_effort")
    if isinstance(raw, str) and raw in EFFORT_CLEAR_VALUES:
        return None
    effort = validate_effort(raw, "pi", PI_EFFORTS)
    return to_pi_thinking_level(effort) if effort is not None else None


class PiExecutor(Executor):
    """Execute agent turns via the Pi coding agent (``pi --mode rpc``)."""

    def __init__(
        self,
        *,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        pi_path: str | None = None,
        gateway: bool = False,
        databricks_profile: str | None = None,
        gateway_host: str | None = None,
        base_url_override: str | None = None,
        base_urls_override: dict[str, str] | None = None,
        openai_wire_api: str | None = None,
        gateway_auth_command: str | None = None,
        gateway_auth_refresh_interval_ms: str | None = None,
        retry_policy: RetryPolicy | None = None,
        bundle_dir: pathlib.Path | None = None,
        agent_name: str | None = None,
        skills_filter: str | list[str] = "all",
        context_files: bool = True,
        system_prompt_mode: str = "append",
        preserve_model_ids: bool = False,
        history_window_turns: int = 0,
    ) -> None:
        """Create a PiExecutor.

        :param cwd: Working directory for the Pi subprocess.
        :param history_window_turns: Maximum user turns per model call. Zero keeps all turns.
        :param context_files: Allow Pi to automatically load context files such
            as AGENTS.md and CLAUDE.md, including the one at the bundle root.
            Explicit agent instructions are unaffected.
        :param system_prompt_mode: ``append`` retains Pi's base prompt;
            ``replace`` uses Omnigent's composed instructions as the base.
        :param os_env: Optional OS environment / sandbox spec.  When set, the
            Pi subprocess is wrapped in the same sandbox other
            harnesses use.
        :param model: Override the model name, e.g. ``"gateway-model-id"``.
        :param preserve_model_ids: Keep exact IDs from a saved inference profile.
        :param pi_path: Absolute path to a ``pi`` CLI binary.  When ``None``
            the executor searches ``PATH``.
        :param gateway: When ``True``, write a ``models.json`` pointing Pi
            at a vendor-neutral gateway. The Databricks Unity Gateway is one
            producer of this transport; generic providers are another.
        :param databricks_profile: Databricks-specific config profile from
            ``~/.databrickscfg``, e.g. ``"<your-profile>"``.  Only used on the
            Databricks producer path. ``None`` falls back to
            ``DATABRICKS_CONFIG_PROFILE`` then the first valid profile.
        :param gateway_host: Gateway workspace host origin, e.g.
            ``"https://example.databricks.com"``.  Set from
            ``HARNESS_PI_GATEWAY_HOST`` (written by the Omnigent workflow layer).
            When set, skips profile host lookup.
        :param base_url_override: Override the workspace host used when
            building Pi's ``models.json``.  Expected to be the Anthropic
            gateway URL from ucode state.json (``base_urls.claude``), e.g.
            ``"https://example.databricks.com/ai-gateway/anthropic"``.
            The host portion is extracted and used as the base for all
            Pi provider URLs.  ``None`` falls back to deriving the host from
            the Databricks profile credentials.
        :param base_urls_override: ucode-provided Pi gateway URLs keyed by
            model family, e.g. ``{"claude": "...", "openai": "..."}``.
        :param openai_wire_api: Configured generic-provider OpenAI wire,
            ``"responses"`` or ``"chat"``. Databricks ignores this and uses
            live Unity Catalog metadata.
        :param gateway_auth_command: Shell command that prints a bearer token,
            e.g.
            ``"databricks auth token --host https://example.databricks.com ..."``
            or ``"printf %s sk-..."``. Set from
            ``HARNESS_PI_GATEWAY_AUTH_COMMAND``. Executed via ``sh -c``
            whenever ``sh`` is available, falling back to the Windows default
            shell only on Windows hosts without ``sh`` on ``PATH``.
        :param gateway_auth_refresh_interval_ms: Token cache lifetime in milliseconds;
            defaults to 15 minutes. Zero resolves credentials on every request.
        :param retry_policy: The spec's ``llm.retry`` budget. Threads
            ``policy.pi.settings()`` into Pi's ``.pi/settings.json``
            before subprocess spawn — Pi natively does exponential
            backoff and Retry-After honoring; this just sets the
            budget. ``None`` resolves to ``RetryPolicy()`` defaults.
            See Phase 1f of ``designs/RETRY_ACROSS_HARNESSES.md``.
        :param bundle_dir: The agent bundle's extracted on-disk path.
            When set, ``<bundle_dir>/skills/<dir>/SKILL.md`` and
            ``<bundle_dir>/.pi/skills/<dir>/SKILL.md`` files are exposed
            to Pi via ``--skill <path>`` based on *skills_filter*,
            ``<bundle_dir>/.pi/extensions`` via ``--extension``, and a
            bundle-root context file (``AGENTS.md`` et al.) is appended
            to the composed system prompt when *context_files* allows.
            A sandboxed Pi is granted read access to the resource
            directories it is passed. ``None`` skips all bundle-resource
            wiring.
        :param agent_name: Optional agent display name. Reserved for
            future use; currently unused by Pi.
        :param skills_filter: Host-skill filter (``"all"`` / ``"none"``
            / ``list[str]``). ``"all"`` (default) lets Pi's
            auto-discovery run AND adds explicit ``--skill`` flags
            for each bundle skill; ``"none"`` adds ``--no-skills``
            so Pi sees zero skills; a list adds ``--no-skills`` plus
            ``--skill`` for each named bundle skill — names not
            present in the bundle are silently skipped.
        """
        if system_prompt_mode not in ("append", "replace"):
            raise ValueError("system_prompt_mode must be 'append' or 'replace'")
        self._system_prompt_mode = system_prompt_mode
        if history_window_turns < 0:
            raise ValueError("history_window_turns must be non-negative")
        self._history_window_turns = history_window_turns
        self._replay_separator = secrets.token_hex(16) if history_window_turns else ""
        resolved_pi = pi_path or _find_pi_cli()
        if not resolved_pi:
            raise ImportError(
                "PiExecutor requires the 'pi' CLI on PATH. "
                "Install it with: npm install -g @earendil-works/pi-coding-agent"
            )
        self._pi_path = resolved_pi
        self._cwd = cwd
        self._os_env_spec = os_env
        self._model_override = model
        self._preserve_model_ids = preserve_model_ids
        self._gateway = gateway
        self._databricks_profile = databricks_profile
        self._gateway_host_override = gateway_host.rstrip("/") if gateway_host else None
        self._base_url_override = base_url_override
        self._base_urls_override = base_urls_override
        if openai_wire_api not in (None, RESPONSES_WIRE_API, CHAT_WIRE_API):
            raise ValueError(f"unsupported Pi OpenAI wire API: {openai_wire_api!r}")
        self._openai_wire_api = openai_wire_api
        self._gateway_model_entries: tuple[model_catalog.ModelEntry, ...] | None = None
        self._gateway_model_wire_apis: dict[str, frozenset[ModelWireAPI]] | None = None
        self._gateway_auth_command = gateway_auth_command
        interval = (
            int(gateway_auth_refresh_interval_ms)
            if gateway_auth_refresh_interval_ms
            else _GATEWAY_AUTH_REFRESH_MS
        )
        if interval < 0:
            raise ValueError("gateway_auth_refresh_interval_ms must be nonnegative")
        self._gateway_auth_refresh_interval_s = interval / 1000
        self._gateway_refresh_after = 0.0
        self._gateway_refresh_task: asyncio.Task[str] | None = None
        self._gateway_auth_lock = asyncio.Lock()
        # Retry policy → Pi's .pi/settings.json before subprocess spawn.
        # See ``RetryPolicy.pi.settings()`` for the schema. Pi natively
        # does exponential backoff + Retry-After honoring; we just set
        # the budget.
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._databricks_host = self._gateway_host_override or ""
        self._databricks_token = ""
        if gateway:
            if self._gateway_host_override is not None and gateway_auth_command is None:
                raise OSError(
                    "PiExecutor(gateway=True) with a gateway workspace host "
                    "requires a gateway auth command."
                )
            if self._gateway_host_override is None and base_url_override:
                parsed = _urlparse(base_url_override)
                self._databricks_host = f"{parsed.scheme}://{parsed.netloc}"

        # Profile-derived gateways use the Databricks default model; explicit
        # gateways receive their concrete model from the producer.
        self._gateway_uses_databricks_profile = bool(
            gateway and self._gateway_host_override is None and base_url_override is None
        )
        self._gateway_workspace_url = (
            self._gateway_model_service_workspace_url() if gateway else None
        )

        # Allowlisted base env for the Pi subprocess — never the full
        # host environ. The spec's os_env.sandbox.env_passthrough is the
        # opt-in for anything beyond the base set (e.g. a provider API
        # key on a direct, non-gateway run).
        self._env: dict[str, str] = _clean_pi_env(
            os_env.sandbox.env_passthrough if os_env is not None and os_env.sandbox else None
        )
        bundle_args = [
            *_resolve_pi_skill_args(skills_filter, bundle_dir),
            *_resolve_pi_bundle_extension_args(bundle_dir),
        ]
        # Confine every Pi invocation, including the initial version probe.
        # PI_CODING_AGENT_DIR joins the filtered environment per RPC spawn.
        sandboxed = _try_sandbox_pi(
            self._pi_path,
            os_env,
            cwd,
            spawn_env_names=[
                *self._env,
                "TMPDIR",
                "PI_CODING_AGENT_DIR",
                _PI_CONVERSATION_ID_ENV_VAR,
            ],
            extra_read_roots=_pi_bundle_resource_roots(bundle_dir, bundle_args),
        )
        self._pi_launch_path = sandboxed.launch_path
        self._sandboxed = sandboxed.sandboxed
        # ``--no-tools`` in pi 0.68.x disables BOTH built-ins AND extension
        # tools by default; we re-enable just the bridged tool names per
        # turn via ``--tools <comma-list>`` in :meth:`_build_env_and_dir`.
        # The combined effect is: pi's native read/bash/edit/write stay
        # off (they don't route through Omnigent policies / history and
        # can 400 against the Databricks Responses API), and the bridge
        # extension's tools are explicitly allowlisted.
        from omnigent.harnesses.pi_native.main import (
            PI_AGENT_SETTLED_MIN_VERSION,
            PI_APPROVE_MIN_VERSION,
            pi_version,
        )

        self._pi_version = pi_version(self._pi_launch_path, env=self._env, cwd=self._cwd)
        # Pi >= 0.80.4 reports ``agent_settled`` once a prompt's run is fully
        # finished; older builds only emit ``agent_end`` per run.
        self._settled_turn_boundary = (
            self._pi_version is not None and self._pi_version >= PI_AGENT_SETTLED_MIN_VERSION
        )
        if not self._settled_turn_boundary:
            logger.warning(
                "PiExecutor: pi %s does not report agent_settled, so turns end at agent_end "
                "and may return before an automatic retry or compaction finishes; upgrade "
                "@earendil-works/pi-coding-agent to >= 0.80.4.",
                ".".join(str(part) for part in self._pi_version)
                if self._pi_version is not None
                else "(unknown version)",
            )
        self._extra_args: list[str] = ["--no-tools"]
        if not context_files:
            self._extra_args.append("--no-context-files")
        if self._pi_version is not None and self._pi_version >= PI_APPROVE_MIN_VERSION:
            # Pre-accept the project-folder trust dialog. Pi 0.79+ shows a
            # blocking TUI prompt on first launch in a directory with .pi/
            # resources. In a runner-driven session there is nobody at the
            # terminal to answer it, so we approve when the flag is supported.
            self._extra_args.append("--approve")
        self._bundle_dir = bundle_dir
        self._agent_name = agent_name
        self._skills_filter = skills_filter
        # Resolve once at construction (the bundle layout doesn't
        # change across turns within a session). Each turn's
        # ``_build_env_and_dir`` copies ``self._extra_args`` so this
        # extension is read-only after init.
        self._extra_args.extend(bundle_args)
        # The bundle-root context file is an automatic context file like the
        # workspace ones Pi discovers, so ``context_files=False`` drops it too.
        self._bundle_context = _read_pi_bundle_context(bundle_dir) if context_files else None
        # Set by Session._wire_sdk_executor().
        self._tool_executor: ToolExecutor | None = None
        self._form_elicitation_handler: FormElicitationHandler | None = None

        self._session_states: dict[str, _PiSessionState] = {}
        self._tool_server: _ToolServer | None = None

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        return True

    def supports_live_message_queue(self) -> bool:
        return True

    def resumes_after_interrupt(self) -> bool:
        return True

    async def enqueue_session_message(  # type: ignore[explicit-any]
        self,
        session_key: str,
        content: str | dict[str, Any],
    ) -> bool:
        """Send a steering message to Pi mid-turn.

        Pi's RPC ``steer`` command injects a user message between tool calls
        within the current agent turn, so the model sees it before its next
        response.
        """
        state = self._session_states.get(session_key)
        if state is None or state.rpc is None:
            return False
        text = content if isinstance(content, str) else str(content)
        try:
            await state.rpc.send_command(
                {
                    "type": "steer",
                    "message": text,
                }
            )
            return True
        except Exception as exc:  # noqa: BLE001 — steer is best-effort; any failure surfaces as False
            logger.debug("PiExecutor: failed to enqueue steer message: %s", exc)
            return False

    async def close_session(self, session_key: str) -> None:
        state = self._session_states.pop(session_key, None)
        if state is not None and state.rpc is not None:
            await state.rpc.close()

    async def _evict_rpc(self, session_key: str, rpc: _PiRpcSession) -> None:
        """Drop *rpc* mid-turn so frames it still emits can't reach the next turn."""
        state = self._session_states.get(session_key)
        if state is not None and state.rpc is rpc:
            self._session_states.pop(session_key, None)
        try:
            await rpc.close()
        except Exception as exc:  # noqa: BLE001 — best-effort teardown on an already-failed turn
            logger.debug("PiExecutor: evicting the RPC session failed: %s", exc)

    async def interrupt_session(self, session_key: str) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.rpc is None:
            return False
        if state.abort_requested:
            return True
        state.abort_requested = True
        try:
            await state.rpc.send_command({"type": "abort", "id": "abort"})
            return True
        except Exception as exc:  # noqa: BLE001 — abort is best-effort
            logger.debug("PiExecutor: interrupt abort failed: %s", exc)
        # The turn may still be running, so drop the process; the next turn
        # replays history, including the interruption marker, in a fresh one.
        try:
            await self.close_session(session_key)
            return True
        except Exception as exc:  # noqa: BLE001 — close failures surface as False
            logger.debug("PiExecutor: session close after interrupt failed: %s", exc)
            return False

    async def close(self) -> None:
        keys = list(self._session_states.keys())
        for key in keys:
            await self.close_session(key)
        if self._tool_server is not None:
            await self._tool_server.stop()
            self._tool_server = None
        refresh, self._gateway_refresh_task = self._gateway_refresh_task, None
        if refresh is not None:
            # Cancelling kills the helper's process group (see _fetch_shell_command_token).
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)

    def _session_key(self, messages: list[Message]) -> str:
        if messages:
            last = messages[-1]
            if last.get("session_id"):
                return str(last["session_id"])
            meta = last.get("metadata", {})
            if meta.get("session_id"):
                return str(meta["session_id"])
        return "__default__"

    async def _resolve_model(self, config: ExecutorConfig | None) -> str | None:
        """
        Determine the model name to pass to Pi.

        ``cfg.model`` (per-request /model override) wins over the spec
        default (``HARNESS_PI_MODEL`` → ``self._model_override``). On the
        Databricks-profile gateway path a missing model resolves from the
        Databricks Claude catalog — Pi's own default may be a direct-provider
        id the gateway rejects. Elsewhere ``None`` lets Pi pick its own default.

        :param config: Optional :class:`ExecutorConfig` whose ``model``
            takes precedence when set.
        :returns: The resolved model string, or ``None`` when both
            sources are unset off the Databricks-profile gateway path.
        """
        cfg = config or ExecutorConfig()
        model = cfg.model or self._model_override
        if model is None and self._gateway_uses_databricks_profile:
            # DATABRICKS-PATCH(pi-live-model-discovery): resolve from the
            # workspace, not the bundled catalog whose legacy `databricks-` ids
            # the gateway answers with `501 … Use Unity Catalog model services`.
            from omnigent.inner.claude_sdk_executor import _resolve_databricks_claude_model

            model_id = await run_sync_on_thread(
                _resolve_databricks_claude_model, self._databricks_profile
            )
            if not isinstance(model_id, str):
                raise TypeError("Databricks model resolution returned a non-string model id")
            return model_id
        # Strip bracket suffixes (e.g. "[1m]") — context-window hints accepted
        # by the direct Anthropic API but not by the Databricks Unity Gateway.
        if model and self._gateway and not self._preserve_model_ids:
            model = re.sub(r"\[.*?\]$", "", model)
        return model

    def _generic_openai_wire_api(self) -> str | None:
        """Return the configured wire only for a non-Databricks gateway."""
        openai_base_url = (self._base_urls_override or {}).get("openai")
        if openai_base_url and not _is_databricks_gateway_base_url(openai_base_url):
            return self._openai_wire_api or CHAT_WIRE_API
        return None

    def _gateway_model_service_workspace_url(self) -> str | None:
        """Return the workspace API origin for Databricks catalog discovery."""
        if self._gateway_uses_databricks_profile:
            return self._databricks_host
        candidates = [
            *(self._base_urls_override or {}).values(),
            self._base_url_override,
            self._gateway_host_override,
        ]
        for candidate in candidates:
            if not candidate:
                continue
            workspace_url = _databricks_workspace_url_for_gateway(
                candidate,
                profile=self._databricks_profile,
            )
            if workspace_url is not None:
                return workspace_url
        return None

    async def _load_gateway_model_wire_apis(self) -> dict[str, frozenset[ModelWireAPI]]:
        """Fetch and cache the live Databricks model catalog."""
        if self._gateway_model_wire_apis is not None:
            return self._gateway_model_wire_apis
        if self._gateway:
            await self._get_gateway_token(before_turn=True)
        workspace_url = self._gateway_workspace_url if self._gateway else None
        if workspace_url is None:
            self._gateway_model_entries = ()
            self._gateway_model_wire_apis = {}
            return self._gateway_model_wire_apis
        try:
            models = await run_sync_on_thread(
                model_catalog.fetch_databricks_model_service_entries,
                workspace_url,
                self._databricks_token,
            )
        except Exception:  # catalog outage uses conservative routing
            logger.warning(
                "Pi could not fetch Databricks model metadata; "
                "the picker will show only the selected model",
                exc_info=True,
            )
            self._gateway_model_entries = ()
            self._gateway_model_wire_apis = {}
            return self._gateway_model_wire_apis
        try:
            metadata_models = await run_sync_on_thread(
                model_catalog.catalog_model_entries,
                "databricks",
            )
            models = await run_sync_on_thread(
                enrich_databricks_model_catalog, models, metadata_models
            )
        except Exception:  # live availability remains authoritative
            logger.info(
                "Pi could not enrich the live Databricks model list with MLflow metadata",
                exc_info=True,
            )
        self._gateway_model_entries = tuple(models)
        self._gateway_model_wire_apis = _databricks_model_wire_catalog(models)
        return self._gateway_model_wire_apis

    async def _ensure_tool_server(self, tools: list[ToolSpec]) -> int | None:
        """Start the authenticated bridge for tools or gateway credentials."""
        if not tools and not self._gateway:
            return None
        if self._tool_server is None:
            self._tool_server = _ToolServer()
            await self._tool_server.start()
        self._tool_server._tool_executor = self._tool_executor
        self._tool_server._policy_gate = self._gate_native_tool
        self._tool_server._gateway_auth = self._get_gateway_token if self._gateway else None
        return self._tool_server.port

    async def _get_gateway_token(self, *, before_turn: bool = False) -> str:
        """Return the cached credential, refreshing it under a lock once it is due.

        The refresh runs in its own task, so a helper too slow for Pi's command
        deadline still finishes and serves later requests. A bridge request waits
        only as long as that deadline allows; a ``before_turn`` request waits for the
        refresh itself. If time runs out, including a helper that outlives its own
        budget, the previous token is served while its ``exp`` claim leaves it valid.
        A helper that exits with an error, or a token without an expiry, still fails
        the request.
        """
        try:
            async with asyncio.timeout(None if before_turn else _GATEWAY_AUTH_TIMEOUT_S):
                async with self._gateway_auth_lock:
                    if time.monotonic() < self._gateway_refresh_after:
                        return self._databricks_token
                    self._gateway_refresh_after = 0.0
                    refresh = self._gateway_refresh_task
                    if refresh is None or refresh.done():
                        refresh = asyncio.create_task(self._refresh_gateway_token())
                        refresh.add_done_callback(_consume_refresh_failure)
                        self._gateway_refresh_task = refresh
                    return await asyncio.shield(refresh)
        except (TimeoutError, _GatewayAuthTimeout) as exc:
            # Read the expiry now against wall time: the monotonic clock stops while a
            # host sleeps, so a deadline derived at fetch time could outlive the token.
            lifetime_s = _seconds_until_token_expiry(self._databricks_token)
            if lifetime_s is not None and lifetime_s > _GATEWAY_TOKEN_REUSE_MARGIN_S:
                logger.warning("Pi gateway credential refresh is slow; reusing the current token")
                return self._databricks_token
            if isinstance(exc, _GatewayAuthTimeout):
                raise
            raise _GatewayAuthTimeout("Pi gateway credential refresh timed out") from None

    async def _refresh_gateway_token(self) -> str:
        """Fetch a credential and cache it until its interval or expiry window comes due."""
        try:
            async with asyncio.timeout(_GATEWAY_TURN_AUTH_TIMEOUT_S + 1):
                if self._gateway_host_override is not None:
                    assert self._gateway_auth_command is not None
                    token = await _fetch_shell_command_token(
                        self._gateway_auth_command, timeout_s=_GATEWAY_TURN_AUTH_TIMEOUT_S
                    )
                else:
                    creds = await run_sync_on_thread(_read_databrickscfg, self._databricks_profile)
                    token = creds.token if creds is not None else None
                    if creds is not None and not self._databricks_host:
                        self._databricks_host = creds.host
                if not isinstance(token, str) or not token.strip():
                    raise _GatewayAuthError("Pi gateway authentication returned no token")
        except _GatewayAuthError:
            raise
        except TimeoutError:
            raise _GatewayAuthTimeout("Pi gateway credential refresh timed out") from None
        except Exception:  # noqa: BLE001 — SDK/helper exceptions may contain credentials
            raise _GatewayAuthError("Pi gateway credential refresh failed") from None
        now = time.monotonic()
        cache_s = self._gateway_auth_refresh_interval_s
        lifetime_s = _seconds_until_token_expiry(token)
        if lifetime_s is not None:
            renew_in_s = max(
                lifetime_s - _GATEWAY_TOKEN_RENEW_BEFORE_EXPIRY_S, _GATEWAY_TOKEN_MIN_RECHECK_S
            )
            cache_s = min(cache_s, renew_in_s)
        self._databricks_token = token
        self._gateway_workspace_url = self._gateway_model_service_workspace_url()
        self._gateway_refresh_after = now + cache_s
        return token

    async def _gate_native_tool(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate a native Pi tool call against Omnigent TOOL_CALL policy.

        Bridges the tool server's :attr:`_ToolServer._policy_gate` to the
        ``_policy_evaluator`` the harness scaffold installs on this executor
        (the same round-trip the Claude SDK executor uses for LLM_REQUEST /
        LLM_RESPONSE policies). Mirrors the claude-native / codex-native
        PreToolUse hooks: the verdict is computed by the Omnigent server
        against the session's full policy set (inherited parent session
        policies + the agent spec's guardrails).

        :param name: Native tool name, e.g. ``"read"`` or ``"bash"``.
        :param args: The tool's argument dict.
        :returns: ``{"block": bool, "reason": str}`` — block on DENY.
            Allow when no evaluator is wired (single-process / test paths).
            TOOL_CALL ASK is collapsed to ALLOW/DENY server-side before the
            verdict returns, so only DENY blocks here.
        """
        # ``_policy_evaluator`` is installed best-effort by the harness
        # scaffold's executor adapter; absent on single-process / pre-turn
        # paths. Same fetch pattern as the Claude SDK executor.
        evaluator = getattr(self, "_policy_evaluator", None)
        if evaluator is None:
            return {"block": False, "reason": ""}
        verdict = await evaluator("PHASE_TOOL_CALL", {"name": name, "arguments": args})
        if verdict.action == "POLICY_ACTION_DENY":
            return {"block": True, "reason": verdict.reason or "blocked by policy"}
        return {"block": False, "reason": ""}

    def _build_env_and_dir(
        self,
        tools: list[ToolSpec],
        tool_server_port: int | None,
        tool_server_token: str | None,
        models_json: _PiModelsConfig | None,
        conversation_id: str | None = None,
    ) -> PiSubprocessConfig:
        """Build env dict, temp dir, and extra CLI args for a Pi subprocess.

        :param tools: Omnigent tool schemas to bridge into Pi.
        :param tool_server_port: TCP port the Omnigent tool server is
            listening on, or ``None`` if no tools need bridging.
        :param tool_server_token: The tool server's bearer token
            (:attr:`_ToolServer.token`), embedded in the generated
            extension so requests authenticate. Non-``None`` whenever
            *tool_server_port* is.
        :param models_json: Provider configuration resolved off-loop before
            allocating session files; ``None`` for Pi-owned configuration.
        :param conversation_id: Server conversation id exported to Pi as
            ``OMNIGENT_SESSION_ID`` so extensions can correlate with the
            conversation from launch. Unset when the turn carries none.
        """
        if self._gateway and models_json is None:
            raise ValueError("Gateway provider configuration must be resolved before startup")
        env = dict(self._env)
        if conversation_id:
            env[_PI_CONVERSATION_ID_ENV_VAR] = conversation_id
        tmp_parent = None
        if self._sandboxed:
            tmp_parent = pathlib.Path.home() / ".pi"
            tmp_parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(prefix="omnigent_pi_", dir=tmp_parent)
        extra_args: list[str] = list(self._extra_args)

        if self._gateway:
            assert tool_server_port is not None and tool_server_token is not None
            assert models_json is not None
            auth_client = _write_gateway_auth_client(tmp_dir, tool_server_port, tool_server_token)
            for provider in models_json["providers"].values():
                provider["apiKey"] = f"!node {shlex.quote(str(auth_client))}"
            models_path = os.path.join(tmp_dir, "models.json")
            with open(models_path, "w") as f:
                json.dump(models_json, f)
            env["PI_CODING_AGENT_DIR"] = tmp_dir
            # Gateway mode relocates Pi's agent root — copy the user's global
            # settings (extensions, packages, …) and symlink install trees so
            # ``pi install`` packages still resolve. See #1423.
            from omnigent.inner.pi_settings import prepare_managed_pi_agent_dir

            prepare_managed_pi_agent_dir(
                pathlib.Path(tmp_dir),
                overlay=self._retry_policy.pi.settings(),
                global_agent_dir=global_pi_agent_dir(
                    env=self._env, workspace=pathlib.Path(self._cwd) if self._cwd else None
                ),
                pi_env=env,
            )
            from omnigent.inner.pi_gateway import pi_gateway_extension_args

            assert models_json is not None
            extra_args.extend(pi_gateway_extension_args(pathlib.Path(tmp_dir), models_json))

        # Pi natively supports retry config via ``.pi/settings.json``
        # (see ``RetryPolicy.pi.settings()`` for schema). On the non-gateway
        # path, merge the retry block into ``<cwd>/.pi/settings.json``.
        # Gateway runs apply retry via :func:`prepare_managed_pi_agent_dir`
        # into the managed agent dir instead.
        if not self._gateway:
            retry_settings = self._retry_policy.pi.settings()
            settings_dir_root = self._cwd or tmp_dir
            settings_path = os.path.join(settings_dir_root, ".pi", "settings.json")
            try:
                if os.path.exists(settings_path):
                    with open(settings_path) as f:
                        existing_settings = json.load(f)
                    if not isinstance(existing_settings, dict):
                        existing_settings = {}
                else:
                    existing_settings = {}
                existing_settings.update(retry_settings)
                os.makedirs(os.path.dirname(settings_path), exist_ok=True)
                with open(settings_path, "w") as f:
                    json.dump(existing_settings, f, indent=2)
            except OSError:
                fallback_path = os.path.join(tmp_dir, ".pi", "settings.json")
                os.makedirs(os.path.dirname(fallback_path), exist_ok=True)
                with open(fallback_path, "w") as f:
                    json.dump(retry_settings, f, indent=2)

        # Generate the Omnigent tool bridge extension if tools are available.
        if tools and tool_server_port is not None:
            if tool_server_token is None:
                # A port without a token would spawn the bridge
                # unauthenticated; fail loud instead.
                raise ValueError("tool_server_token is required when tool_server_port is set")
            ext_path = os.path.join(tmp_dir, "omnigent_tools.js")
            with open(ext_path, "w") as f:
                f.write(_generate_extension_js(tool_server_port, tools, tool_server_token))
            extra_args.extend(["--extension", ext_path])
            # Allowlist the bridged tool names. ``--no-tools`` (set in
            # __init__) disables every tool by default in pi 0.68+;
            # ``--tools`` adds specific names back. Without this pass
            # the bridge extension's tools register but pi never
            # exposes them to the LLM — symptom: model replies "I
            # don't have a calculate tool available."
            tool_names = [
                name for name in (s.get("name") for s in tools) if isinstance(name, str) and name
            ]
            # Pi's ``formatSkillsForPrompt`` (system-prompt.js:33,112)
            # gates skill-index injection on ``selectedTools`` including
            # ``"read"``. Pi's native ``read`` is a local filesystem read
            # that runs in-process and never traverses the bridged /mcp
            # path — so enabling it lets the model see (and load) the skills
            # we wired via ``--skill <path>``. As a native tool it would
            # otherwise escape all guardrails, so the generated extension's
            # ``tool_call`` hook routes it (and any other native tool) through
            # an Omnigent TOOL_CALL policy verdict; see
            # :func:`_generate_extension_js` and
            # :meth:`PiExecutor._gate_native_tool`.
            if self._skills_filter != "none":
                tool_names.append("read")
            if tool_names:
                extra_args.extend(["--tools", ",".join(tool_names)])

        if self._history_window_turns:
            history_path = pathlib.Path(tmp_dir) / "omnigent_history.js"
            history_path.write_text(
                _history_window_extension(self._history_window_turns, self._replay_separator),
                encoding="utf-8",
            )
            extra_args.extend(["--extension", str(history_path)])

        return PiSubprocessConfig(env=env, tmp_dir=tmp_dir, extra_args=extra_args)

    async def _available_thinking_levels(self, rpc: _PiRpcSession) -> list[str] | None:
        """Ask Pi which thinking levels the current model offers.

        :returns: The reported levels, or ``None`` when Pi did not answer (an
            older build, a busy stream) — the caller then skips clamping.
        """
        try:
            response = await rpc.request(
                {"type": "get_available_thinking_levels", "id": "thinking_levels"},
                "get_available_thinking_levels",
            )
        except Exception:  # a probe failure must not sink the turn
            logger.debug("PiExecutor: get_available_thinking_levels failed", exc_info=True)
            return None
        data = response.get("data") if response else None
        levels = data.get("levels") if isinstance(data, dict) else None
        if not isinstance(levels, list):
            return None
        return [level for level in levels if isinstance(level, str)]

    async def _compaction_complete(
        self,
        rpc: _PiRpcSession | None,
        result: dict[str, JsonValue],
        model: str | None,
    ) -> CompactionComplete:
        """Report a settled turn's compaction with Pi's compacted context.

        :param rpc: A settled Pi session, or ``None`` for a summary-only fallback.
        :param result: The ``compaction_end`` result carrying Pi's summary.
        :param model: The turn's model.
        :returns: The compaction event; summary-only if Pi did not export its context.
        """
        response = None
        if rpc is not None:
            try:
                response = await rpc.request(
                    {"type": "get_messages", "id": "compacted_messages"},
                    "get_messages",
                )
            except Exception:  # a failed export still persists the summary
                logger.debug("PiExecutor: get_messages failed after compaction", exc_info=True)
        data = response.get("data") if response else None
        pi_messages = data.get("messages") if isinstance(data, dict) else None
        tokens_after = result.get("estimatedTokensAfter")
        return CompactionComplete(
            summary=cast(str, result["summary"]),
            token_count=tokens_after if isinstance(tokens_after, int) else 0,
            model=model,
            compacted_messages=(
                _pi_compacted_history(pi_messages) or None
                if isinstance(pi_messages, list)
                else None
            ),
        )

    async def _evict_with_compaction(
        self,
        session_key: str,
        rpc: _PiRpcSession,
        result: dict[str, JsonValue],
        model: str | None,
    ) -> CompactionComplete:
        """Stop a failed turn and preserve its checkpoint before eviction.

        Discard retry output while abort settles. If settlement fails, retain
        only the summary rather than exporting context from an active turn.

        :param session_key: Session to evict.
        :param rpc: The failed turn's Pi process.
        :param result: Latest successful compaction result.
        :param model: The turn's model.
        :returns: A full checkpoint when settled, otherwise its summary only.
        """
        settled = False
        try:
            try:
                async with asyncio.timeout(_TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S):
                    await rpc.send_command({"type": "abort", "id": "compaction_abort"})
                    while (line := await rpc.read_line()) is not None:
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        if event.get("type") == "agent_settled":
                            settled = True
                            break
                        if event.get("type") == "compaction_end":
                            latest = event.get("result")
                            if isinstance(latest, dict) and isinstance(latest.get("summary"), str):
                                result = latest
            except Exception:  # preserve the summary even if abort or settlement fails
                logger.debug(
                    "PiExecutor: compaction settlement failed before eviction", exc_info=True
                )
            if not settled:
                logger.warning(
                    "PiExecutor: preserving only the compaction summary before eviction; "
                    "recent kept context is unavailable"
                )
            return await self._compaction_complete(rpc if settled else None, result, model)
        finally:
            await self._evict_rpc(session_key, rpc)

    async def _apply_thinking_level(
        self,
        state: _PiSessionState,
        rpc: _PiRpcSession,
        thinking: str | None,
        *,
        spawned: bool,
    ) -> None:
        """Make the live Pi session run at *thinking*, clamping if unsupported.

        A fresh spawn already carries the level on its argv, so it only needs
        an RPC when the model doesn't offer that rung; a live session gets
        ``set_thinking_level`` whenever the requested level changed.

        :param state: Session state whose ``applied_thinking`` is updated.
        :param rpc: The live Pi RPC session.
        :param thinking: Requested level in Pi vocabulary, or ``None`` to leave
            the session alone (clear-to-default is a no-op mid-session).
        :param spawned: ``True`` when *rpc* was just spawned with ``--thinking``.
        """
        if thinking is None:
            return
        if not spawned and thinking == state.applied_thinking:
            return
        supported = await self._available_thinking_levels(rpc)
        level = nearest_pi_thinking_level(thinking, supported) if supported else None
        if level is None:
            level = thinking
        if level != thinking:
            logger.warning(
                "PiExecutor: model %s does not support thinking level %r; using %r",
                state.model,
                thinking,
                level,
            )
        elif spawned:
            return
        await rpc.send_command(
            {"type": "set_thinking_level", "level": level, "id": f"thinking_{level}"}
        )
        state.applied_thinking = thinking

    def _with_bundle_context(self, system_prompt: str) -> str:
        """Append bundle context unless the prompt already starts with it."""
        context = self._bundle_context
        if not context or _squash_ws(system_prompt).startswith(_squash_ws(context)):
            return system_prompt
        return f"{system_prompt}\n\n{context}" if system_prompt else context

    async def _ensure_rpc(
        self,
        session_key: str,
        system_prompt: str,
        model: str | None,
        tools: list[ToolSpec],
        thinking: str | None = None,
        conversation_id: str | None = None,
    ) -> _PiRpcSession:
        """Get or create a Pi RPC subprocess for the given session.

        :param thinking: Pi thinking level for a fresh spawn (``--thinking``).
            A change on a live process is applied over RPC instead — see
            :meth:`_apply_thinking_level` — so it is not part of the reuse
            signature. A model change respawns, which re-asserts the level.
        :param conversation_id: Server conversation id exported to the Pi
            subprocess as ``OMNIGENT_SESSION_ID`` on every spawn.
        """
        state = self._session_states.setdefault(session_key, _PiSessionState())

        effective_model = model

        if (
            state.rpc is not None
            and state.rpc.process is not None
            and state.rpc.process.returncode is None
            and state.system_prompt == system_prompt
            and state.model == effective_model
        ):
            return state.rpc

        wire_catalog = await self._load_gateway_model_wire_apis()
        models_json = None
        if self._gateway:
            models_json = await run_sync_on_thread(
                _build_models_json,
                self._gateway_workspace_url or self._databricks_host,
                "",  # The session's credential helper is attached when writing models.json.
                self._base_urls_override,
                model=effective_model,
                catalog_models=self._gateway_model_entries or (),
                model_wire_apis=wire_catalog,
                openai_wire_api=self._openai_wire_api,
            )

        if state.rpc is not None:
            await state.rpc.close()

        tool_server_port = await self._ensure_tool_server(tools)
        tool_server_token = self._tool_server.token if self._tool_server is not None else None
        subprocess_config = self._build_env_and_dir(
            tools, tool_server_port, tool_server_token, models_json, conversation_id
        )
        env = subprocess_config.env
        tmp_dir = subprocess_config.tmp_dir
        extra_args = subprocess_config.extra_args

        rpc = _PiRpcSession()
        rpc._tmp_dir = tmp_dir

        # For Databricks models, prefix with the provider name so Pi resolves
        # the model from our custom provider in models.json.
        pi_model: str | None
        if self._gateway and effective_model:
            provider = _pi_provider_for_model(
                effective_model,
                wire_catalog.get(effective_model.lower()),
                generic_openai_wire_api=self._generic_openai_wire_api(),
                only_family=_only_configured_family(self._base_urls_override),
            )
            pi_model = f"{provider}/{effective_model}"
        else:
            pi_model = effective_model

        await rpc.start(
            self._pi_launch_path,
            env=env,
            cwd=self._cwd,
            model=pi_model or None,
            system_prompt=self._with_bundle_context(system_prompt) or None,
            system_prompt_mode=self._system_prompt_mode,
            thinking=thinking,
            extra_args=extra_args or None,
        )
        state.rpc = rpc
        state.system_prompt = system_prompt
        state.model = effective_model
        state.applied_thinking = thinking
        state._has_sent_prompt = False
        return rpc

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        if self._gateway:
            try:
                await self._get_gateway_token(before_turn=True)
            except OSError as exc:
                yield ExecutorError(message=str(exc), retryable=False)
                return
        session_key = self._session_key(messages)
        model = await self._resolve_model(config)
        try:
            thinking = _pi_thinking_from_config(config)
        except ValueError as exc:
            yield ExecutorError(message=str(exc), retryable=False)
            return

        prior_rpc = (self._session_states.get(session_key) or _PiSessionState()).rpc
        try:
            rpc = await self._ensure_rpc(
                session_key,
                system_prompt,
                model,
                tools,
                thinking,
                _conversation_id_from_config(config),
            )
        except Exception as exc:  # noqa: BLE001 — executor boundary surfaces startup errors as ExecutorError
            yield ExecutorError(message=f"Failed to start Pi: {exc}")
            return

        turn_state = self._session_states.get(session_key)
        if turn_state is not None:
            try:
                await self._apply_thinking_level(
                    turn_state, rpc, thinking, spawned=rpc is not prior_rpc
                )
            except Exception as exc:  # noqa: BLE001 — executor boundary: an effort failure must not sink the turn
                logger.warning("PiExecutor: could not apply thinking level: %s", exc)

        # Build the prompt to send to Pi.  On the first turn of a new Pi
        # process, if there are prior messages (e.g. parent history passed
        # to a sub-agent), we serialize the full conversation so Pi has
        # context.  On subsequent turns the Pi process already has context,
        # so we only send the latest user message.
        state = self._session_states.get(session_key)
        is_first_turn = state is not None and not state._has_sent_prompt

        prompt = _build_pi_prompt(
            messages,
            is_first_turn=is_first_turn,
            after_interrupt=state is not None and state.abort_requested,
            history_window_turns=self._history_window_turns,
            replay_separator=self._replay_separator,
        )

        if not prompt:
            # No prompt built (e.g. empty message list on a resumed session) —
            # end the turn with no assistant text rather than fabricating one.
            yield TurnComplete(response=None)
            return

        if state is not None:
            state._has_sent_prompt = True

        # Send prompt command. Pi's JSONL protocol carries text in ``message``
        # and images in a native ``images`` field. Split multimodal blocks into
        # both (rather than JSON-encoding them into the text) so the model
        # actually receives attached images instead of a base64 text blob (#515).
        message: str
        images: list[dict[str, str]] = []
        if isinstance(prompt, list):
            try:
                message, images = _split_pi_prompt(prompt)
            except Exception as exc:  # noqa: BLE001 — prompt-prep boundary: any failure (malformed/unsupported block, bad data URI) surfaces as ExecutorError, never an uncaught crash, matching the send_command path below
                yield ExecutorError(message=f"Failed to prepare prompt for Pi: {exc}")
                return
        else:
            message = prompt
        cmd_id = f"turn_{id(messages)}"
        # streamingBehavior='followUp' lets Pi queue the prompt when its isStreaming
        # flag is still set after a race with a not-yet-confirmed-dead subprocess,
        # rather than surfacing the raw 'Agent is already processing' protocol error.
        command: CodexEvent = {
            "type": "prompt",
            "message": message,
            "id": cmd_id,
            "streamingBehavior": "followUp",
        }
        if images:
            command["images"] = images
        # Consume the pending interrupt before awaiting the write: the prompt
        # above already carries its marker, and an ``interrupt_session()`` that
        # lands while the write is parked on a full pipe sets the flag for
        # *this* turn, so clearing it afterwards would erase that request.
        consumed_abort = state is not None and state.abort_requested
        if state is not None:
            state.abort_requested = False
        try:
            await rpc.send_command(command)
        except Exception as exc:  # noqa: BLE001 — executor boundary surfaces prompt-send errors as ExecutorError
            if state is not None and consumed_abort:
                # The prompt never reached Pi, so its marker is still owed.
                state.abort_requested = True
            yield ExecutorError(message=f"Failed to send prompt to Pi: {exc}")
            return

        # Read events until the turn boundary: ``agent_settled`` on pi >= 0.80.4,
        # where one prompt may span several ``agent_end`` runs (retry, compaction,
        # queued continuation); ``agent_end`` on older builds without settlement.
        settled_boundary = self._settled_turn_boundary
        response_text = ""
        streamed_any = False
        # Text deltas already yielded for the assistant message in flight. If
        # that message then fails, pi regenerates it on retry; appending the new
        # text after the partial one would corrupt an append-only consumer.
        message_streamed_text = False
        # Per-LLM-call token usage captured from each assistant message pi
        # forwards (``message_end`` is the capture site; ``agent_end`` is a
        # fallback). Summed into a turn-level usage dict at completion so a
        # multi-step (tool-loop) turn bills for every call, not just the
        # last. Empty when pi reports no usage — cost tracking is skipped.
        message_usages: list[_PiMessageUsage] = []
        # Error reported by a ``message_end`` (stopReason=error); cleared when a
        # later message completes (pi recovered) and surfaced at the turn
        # boundary so every terminal frame is consumed off the RPC stream.
        pending_error: str | None = None
        # True between an errored ``message_end`` and the ``agent_end`` pi
        # emits right after it; only that gap uses the short drain budget.
        awaiting_error_agent_end = False
        # Latest successful compaction this turn, reported at settlement so a
        # restarted Pi process resumes from the compacted context.
        compaction_result: dict[str, JsonValue] | None = None

        while True:
            line = await rpc.read_line(
                timeout=_TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S
                if awaiting_error_agent_end
                else _TURN_STDOUT_IDLE_TIMEOUT_S
            )
            if line is None:
                if not rpc.stdout_at_eof():
                    if not awaiting_error_agent_end:
                        # Idle timeout, not process death: pi's stdout reader is
                        # still running (e.g. a long silent tool call). Keep waiting;
                        # a dead pi delivers EOF, and the harness watchdog bounds hangs.
                        logger.debug(
                            "PiExecutor: stdout idle past budget; pi still running, waiting"
                        )
                        continue
                    # The agent_end that always follows an errored message never
                    # came; the session's state is unknown, so don't reuse it.
                    if settled_boundary:
                        await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(
                        message=pending_error or "Pi stopped responding after an error"
                    )
                    return
                # EOF: pi exited mid-turn.
                stderr = "\n".join(rpc._stderr_lines) if rpc._stderr_lines else ""
                stderr_suffix = f" Stderr: {stderr}" if stderr else ""
                if settled_boundary:
                    await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(
                        message=pending_error
                        or f"Pi process ended before the turn settled.{stderr_suffix}"
                    )
                elif pending_error is not None:
                    yield ExecutorError(message=pending_error)
                elif not streamed_any and not response_text:
                    yield ExecutorError(
                        message=f"Pi process ended without response.{stderr_suffix}"
                    )
                else:
                    turn_usage = _aggregate_pi_turn_usage(message_usages, model)
                    _notify_usage_from_dict(model=model, usage=turn_usage)
                    yield TurnComplete(
                        response=response_text,
                        usage=dict(turn_usage) if turn_usage is not None else None,
                    )
                return

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                logger.debug("PiExecutor: non-JSON line: %s", line[:200])
                continue

            raw_event_type = event.get("type")
            event_type: str | None = raw_event_type if isinstance(raw_event_type, str) else None

            # Skip the command-ack response.
            if event_type == "response":
                if not event.get("success", True):
                    if settled_boundary:
                        await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(message=event.get("error", "Pi command failed"))
                    return
                continue

            if event_type == "message_start":
                message_streamed_text = False
                continue

            # Streaming text and thinking deltas.
            if event_type == "message_update":
                ame = event.get("assistantMessageEvent", {})
                ame_type = ame.get("type")
                if ame_type == "text_delta":
                    raw_delta = ame.get("delta")
                    if isinstance(raw_delta, str) and raw_delta:
                        yield TextChunk(text=raw_delta)
                        response_text += raw_delta
                        streamed_any = True
                        message_streamed_text = True
                elif ame_type == "thinking_start":
                    # Anchors the "Thinking…" indicator before the first delta.
                    yield ReasoningChunk(delta="", event_type="reasoning_started")
                elif ame_type == "thinking_delta":
                    raw_delta = ame.get("delta")
                    if isinstance(raw_delta, str) and raw_delta:
                        # Reasoning stays out of response_text — it is not assistant text.
                        yield ReasoningChunk(delta=raw_delta, event_type="reasoning_text")
                continue

            # Both lifecycle events must retain the same Pi-owned correlation ID.
            call_id = event.get("toolCallId")
            if event_type in {"tool_execution_start", "tool_execution_end"}:
                if not isinstance(call_id, str) or not call_id:
                    continue

            if event_type == "tool_execution_start":
                tool_name = event.get("toolName", "unknown")
                args = event.get("args", {})
                yield ToolCallRequest(
                    name=tool_name,
                    args=args if isinstance(args, dict) else {},
                    metadata={
                        "call_id": call_id,
                        "internally_executed": not any(t.get("name") == tool_name for t in tools),
                    },
                )
                continue

            if event_type == "tool_execution_end":
                tool_name = event.get("toolName", "unknown")
                is_error = event.get("isError", False)
                result = event.get("result")
                # Pi may report isError at the top level OR only inside
                # the result dict (result.isError).  Check both.
                if isinstance(result, dict) and result.get("isError"):
                    is_error = True
                # Detect policy-blocked results coming back from the tool
                # server.  The _execute_tool callback returns
                # {"blocked": True, "reason": "..."} when a policy blocks
                # the call.  By the time it reaches us, the result may be:
                #   - a dict with "blocked" key (direct)
                #   - a dict with "content" list containing JSON text (from Pi extension)
                #   - a string containing JSON with "blocked" key
                result_str = str(result) if result is not None else ""
                is_blocked = False

                def _check_blocked(obj: JsonValue) -> BlockedCheck:
                    """Check if obj represents a blocked tool result."""
                    if isinstance(obj, dict):
                        if obj.get("blocked"):
                            return BlockedCheck(blocked=True, reason=str(obj.get("reason", obj)))
                        # Pi extension wraps in {content: [{type:"text", text:"..."}]}
                        content = obj.get("content")
                        if isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and item.get("type") == "text":
                                    text = item.get("text")
                                    if not isinstance(text, str):
                                        continue
                                    try:
                                        parsed = json.loads(text)
                                        if isinstance(parsed, dict) and parsed.get("blocked"):
                                            return BlockedCheck(
                                                blocked=True,
                                                reason=str(parsed.get("reason", text)),
                                            )
                                    except (json.JSONDecodeError, TypeError):
                                        pass
                    elif isinstance(obj, str):
                        try:
                            parsed = json.loads(obj)
                            if isinstance(parsed, dict) and parsed.get("blocked"):
                                return BlockedCheck(
                                    blocked=True,
                                    reason=str(parsed.get("reason", obj)),
                                )
                        except (json.JSONDecodeError, TypeError):
                            pass
                    return BlockedCheck(blocked=False, reason="")

                if is_error:
                    check = _check_blocked(result)
                    is_blocked = check.blocked
                    if is_blocked:
                        result_str = check.reason

                if is_blocked:
                    status = ToolCallStatus.BLOCKED
                elif is_error:
                    status = ToolCallStatus.ERROR
                else:
                    status = ToolCallStatus.SUCCESS

                yield ToolCallComplete(
                    name=tool_name,
                    status=status,
                    result=result,
                    error=result_str if (is_error or is_blocked) else "",
                    metadata={"call_id": call_id},
                )
                continue

            # ``agent_end`` closes one agent run. On pi >= 0.80.4 the turn goes on
            # until ``agent_settled`` (pi may retry, compact and re-run, or continue
            # with a queued message); older pi ends the turn here.
            if event_type == "agent_end":
                awaiting_error_agent_end = False
                end_messages = event.get("messages", [])
                if not response_text and pending_error is None:
                    for m in reversed(end_messages):
                        if m.get("role") == "assistant":
                            content = m.get("content", [])
                            if isinstance(content, str):
                                response_text = content
                            elif isinstance(content, list):
                                text_parts: list[str] = []
                                for part in content:
                                    if not (isinstance(part, dict) and part.get("type") == "text"):
                                        continue
                                    part_text = part.get("text")
                                    if isinstance(part_text, str):
                                        text_parts.append(part_text)
                                response_text = "".join(text_parts)
                            break
                # Fallback usage capture: if no ``message_end`` carried
                # usage, pull it from the last assistant message in
                # ``messages`` (only the last — ``messages`` may hold the
                # whole conversation, so summing it would overcount).
                if not message_usages and isinstance(end_messages, list):
                    for m in reversed(end_messages):
                        captured = _extract_pi_turn_usage(m, model)
                        if captured is not None:
                            message_usages.append(captured)
                            break
                if settled_boundary:
                    continue
                if pending_error is not None:
                    yield ExecutorError(message=pending_error)
                    return
                turn_usage = _aggregate_pi_turn_usage(message_usages, model)
                _notify_usage_from_dict(model=model, usage=turn_usage)
                yield TurnComplete(
                    response=response_text,
                    usage=dict(turn_usage) if turn_usage is not None else None,
                )
                return

            # ``agent_settled``: no retry, compaction or queued continuation is
            # left, so the stream is clean for the next turn on this session.
            if event_type == "agent_settled" and settled_boundary:
                # A failed turn still reports it: the kept pi process stays compacted.
                if compaction_result is not None:
                    compaction = await self._compaction_complete(rpc, compaction_result, model)
                    if state is not None and state.abort_requested:
                        # An interrupted turn's events are discarded, so replay history instead.
                        await self._evict_rpc(session_key, rpc)
                    yield compaction
                if pending_error is not None:
                    yield ExecutorError(message=pending_error)
                    return
                turn_usage = _aggregate_pi_turn_usage(message_usages, model)
                _notify_usage_from_dict(model=model, usage=turn_usage)
                yield TurnComplete(
                    response=response_text,
                    usage=dict(turn_usage) if turn_usage is not None else None,
                )
                return

            # message_end carries one completed assistant message, whose
            # ``usage`` object holds that LLM call's token counts — collect
            # each for the turn-level sum before handling error stop reasons.
            if event_type == "message_end":
                msg = event.get("message", {})
                if isinstance(msg, dict):
                    captured = _extract_pi_turn_usage(msg, model)
                    if captured is not None:
                        message_usages.append(captured)
                    raw_stop = msg.get("stopReason")
                    stop: str | None = raw_stop if isinstance(raw_stop, str) else None
                    if stop == "aborted" and state is not None and state.abort_requested:
                        # Read on to the run's boundary so the kept process is idle.
                        continue
                    if stop == "aborted" or (
                        stop == "error" and settled_boundary and message_streamed_text
                    ):
                        # Never append regenerated text after a failed streamed reply.
                        if settled_boundary:
                            if compaction_result is not None:
                                yield await self._evict_with_compaction(
                                    session_key, rpc, compaction_result, model
                                )
                            else:
                                await self._evict_rpc(session_key, rpc)
                        yield ExecutorError(message=str(msg.get("errorMessage", stop)))
                        return
                    if stop == "error":
                        error = str(msg.get("errorMessage", stop))
                        # pi emits the run's ``agent_end`` right after an errored
                        # call; consume it (and on pi >= 0.80.4 the retry or
                        # settlement that follows) rather than leave it queued.
                        pending_error = error
                        awaiting_error_agent_end = True
                    elif stop is not None:
                        # A later completed assistant message means pi recovered.
                        pending_error = None
                continue

            if event_type == "compaction_end" and settled_boundary:
                result = event.get("result")
                if isinstance(result, dict) and isinstance(result.get("summary"), str):
                    compaction_result = result
                if event.get("willRetry") and message_streamed_text:
                    # Overflow recovery re-runs the prompt, replacing a
                    # truncated message whose text already streamed.
                    if compaction_result is not None:
                        yield await self._evict_with_compaction(
                            session_key, rpc, compaction_result, model
                        )
                    else:
                        await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(
                        message=(
                            "Pi's response was truncated and it compacted the context to "
                            "retry, but the partial response was already streamed."
                        )
                    )
                    return
                continue

            if event_type == "extension_ui_request":
                try:
                    await self._handle_extension_ui_request(event, rpc)
                except Exception as exc:  # noqa: BLE001 — executor boundary
                    await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(message=f"Failed to answer Pi extension UI request: {exc}")
                    return
                continue

            logger.debug("PiExecutor: ignoring event type=%s", event_type)

    async def _handle_extension_ui_request(
        self,
        event: dict[str, Any],
        rpc: _PiRpcSession,
    ) -> None:
        """Park a Pi extension dialog on the web UI and write the RPC reply."""
        from omnigent.pi_extension_ui import (
            is_dialog_method,
            is_fire_and_forget_method,
            timeout_seconds,
            to_elicitation_params,
            to_ui_response,
        )

        method = event.get("method")
        if is_fire_and_forget_method(method) or not is_dialog_method(method):
            return
        try:
            params = to_elicitation_params(event)
        except ValueError:
            logger.debug("PiExecutor: malformed extension_ui_request: %s", event)
            await rpc.send_command(to_ui_response(event, None))
            return
        handler = self._form_elicitation_handler
        result = None
        if handler is not None:
            timeout_s = timeout_seconds(event)
            request_id = event.get("id")
            elicitation_id = f"elicit_pi_{request_id or secrets.token_hex(16)}"
            try:
                if timeout_s is not None:
                    result = await asyncio.wait_for(
                        handler(elicitation_id, params), timeout=timeout_s
                    )
                else:
                    result = await handler(elicitation_id, params)
            except TimeoutError:
                result = None
            except Exception:
                logger.exception("PiExecutor: form elicitation handler failed")
                result = None
        await rpc.send_command(to_ui_response(event, result))
