"""MCP server connections with tool discovery and caching.

``McpServerConnection`` wraps a single MCP server (stdio or HTTP)
and exposes ``connect()`` / ``call_tool()`` / ``close()``. Each
connection runs a long-lived lifecycle task that owns the
transport + ``ClientSession`` for the connection's full lifespan
so resource teardown happens on the same task that opened them
(anyio cancel-scope identity).

The runner's :class:`omnigent.runner.mcp_manager.RunnerMcpManager`
is the only production consumer; see designs/RUNNER_MCP.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shlex
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

import httpx
from anyio.streams.memory import (
    MemoryObjectReceiveStream,
    MemoryObjectSendStream,
)
from cachetools import TTLCache
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from mcp.types import (
    CONNECTION_CLOSED,
    CallToolRequest,
    CallToolRequestParams,
    CallToolResult,
    ClientRequest,
    ContentBlock,
    ElicitRequestParams,
    ElicitResult,
    ErrorData,
    ImageContent,
    TextContent,
)
from mcp.types import Tool as McpToolDef

from omnigent.runner.identity import strip_runner_auth_secrets
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result, native_image_payload
from omnigent.spec.types import MCPServerConfig, RetryPolicy

_T = TypeVar("_T")

# Type aliases for the (read, write) stream pair returned by MCP
# transports. Uses anyio's concrete stream types parameterized
# over the MCP session message type.
_ReadStream = MemoryObjectReceiveStream[SessionMessage | Exception]
_WriteStream = MemoryObjectSendStream[SessionMessage]

_logger = logging.getLogger(__name__)


# Default retry policy for MCP connection-level reconnection
# (transport died, server crashed). Separate from the tool-level
# retry in workflow.py, which handles call timeouts. These
# defaults give a flaky server ~6s to restart (1s + 2s + 4s
# backoff with jitter across 3 reconnect attempts).
_MCP_RECONNECT_DEFAULTS = RetryPolicy(
    max_retries=2,
    backoff_base_s=1.0,
    backoff_max_s=10.0,
)

# Circuit breaker: trips after this many consecutive exhausted
# call_tool invocations (each of which already retried
# max_retries reconnections). 5 failures × 3 reconnects each
# = 15 total reconnect attempts before the breaker trips.
_CIRCUIT_BREAKER_THRESHOLD = 5


def _resolve_databricks_token(profile: str) -> str:
    """
    Resolve an OAuth bearer token from a Databricks config profile.

    Uses the Databricks SDK's ``WorkspaceClient`` to read
    ``~/.databrickscfg`` and obtain a fresh token. The client is
    NOT cached here — token resolution happens once per
    ``connect()`` call and the token is short-lived (typically 1h).

    :param profile: Databricks config profile name, e.g.
        ``"<your-profile>"``.
    :returns: A bearer token string.
    :raises ImportError: If ``databricks-sdk`` is not installed.
    :raises RuntimeError: If the profile cannot resolve a token
        (bad profile, expired credentials, network error).
    """
    try:
        from databricks.sdk import WorkspaceClient
    except ImportError:
        raise ImportError(
            "databricks-sdk is required for MCP Databricks auth (pip install databricks-sdk)"
        ) from None

    try:
        client = WorkspaceClient(profile=profile)
        result = client.config.authenticate()
        # SDK returns either a dict (newer versions) or a callable
        # that produces headers (older versions).
        headers: dict[str, str] = result if isinstance(result, dict) else result(None)
        auth_header = headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header[len("Bearer ") :]
        # Some auth flows return the token directly.
        return auth_header
    except Exception as exc:
        raise RuntimeError(
            f"Failed to resolve Databricks token from profile {profile!r}: {exc}"
        ) from exc


# Seconds to wait after tripping before allowing a single
# half-open probe. Long enough that a restarting server has
# time to come back; short enough that recovery isn't delayed
# excessively.
_CIRCUIT_BREAKER_COOLDOWN_SECONDS = 30.0


class McpServerDisabledError(Exception):
    """
    Raised when the circuit breaker has tripped for an MCP server.

    Indicates that the server has failed too many consecutive times
    and is temporarily disabled. The caller should not retry
    immediately — the breaker will automatically allow a probe
    after the cooldown period elapses.

    :param server_name: The MCP server name, e.g. ``"github"``.
    :param consecutive_failures: How many consecutive call_tool
        invocations have failed, e.g. ``5``.
    :param cooldown_remaining: Seconds until the next probe is
        allowed, e.g. ``22.5``.
    """

    def __init__(
        self,
        server_name: str,
        consecutive_failures: int,
        cooldown_remaining: float,
    ) -> None:
        """
        :param server_name: The MCP server name, e.g. ``"github"``.
        :param consecutive_failures: Number of consecutive failures
            that triggered the breaker.
        :param cooldown_remaining: Seconds remaining in the cooldown
            period before a probe is allowed.
        """
        self.server_name = server_name
        self.consecutive_failures = consecutive_failures
        self.cooldown_remaining = cooldown_remaining
        super().__init__(
            f"MCP server {server_name!r} is temporarily disabled "
            f"after {consecutive_failures} consecutive failures. "
            f"Will allow a probe in {cooldown_remaining:.0f}s."
        )


class McpElicitationRequired(Exception):
    """
    Raised when an MCP server returns ``InputRequiredResult`` (MRTR).

    The server needs user input (e.g. approval, form data) before it
    can execute the tool. The caller should surface the elicitation
    to the user, gather their response, and retry ``call_tool`` with
    the user's ``inputResponses`` and the opaque ``requestState``.

    :param input_requests: The ``inputRequests`` map from the
        ``InputRequiredResult``, keyed by server-assigned id.
        Values are request objects (e.g. ``elicitation/create``
        params).
    :param request_state: The opaque ``requestState`` string from
        the server. Must be echoed back verbatim on retry.
    :param tool_name: The tool that was called, e.g. ``"get_me"``.
    :param arguments: The original tool arguments dict.
    """

    def __init__(
        self,
        input_requests: dict[str, Any],
        request_state: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> None:
        """
        :param input_requests: Server's ``inputRequests`` map.
        :param request_state: Opaque state to echo on retry.
        :param tool_name: The tool name, e.g. ``"get_me"``.
        :param arguments: The original tool arguments.
        """
        self.input_requests = input_requests
        self.request_state = request_state
        self.tool_name = tool_name
        self.arguments = arguments
        super().__init__(f"MCP server requires user input before executing tool {tool_name!r}")


@dataclass
class _CircuitBreaker:
    """
    Per-server circuit breaker that trips after repeated failures.

    Tracks consecutive ``call_tool`` failures (where each call has
    already exhausted its reconnect retries). After
    ``failure_threshold`` consecutive failures, the breaker trips
    and rejects calls immediately for ``cooldown_seconds``. After
    the cooldown, one probe call is allowed (half-open state): if
    it succeeds, the breaker resets; if it fails, it re-trips.

    Three states:

    - **CLOSED**: Normal operation — calls proceed.
    - **OPEN**: Tripped — calls fail immediately with
      :class:`McpServerDisabledError`.
    - **HALF-OPEN**: Cooldown elapsed — one probe call allowed.

    :param failure_threshold: Number of consecutive failures before
        tripping, e.g. ``5``.
    :param cooldown_seconds: Seconds to stay open before allowing
        a half-open probe, e.g. ``30.0``.
    """

    failure_threshold: int
    cooldown_seconds: float
    _consecutive_failures: int = field(default=0, init=False, repr=False)
    _tripped_at: float | None = field(default=None, init=False, repr=False)

    def pre_call(self, server_name: str) -> None:
        """
        Check whether a call is allowed.

        In CLOSED state, always allows. In OPEN state, raises
        :class:`McpServerDisabledError`. In HALF-OPEN state
        (cooldown elapsed), allows one probe call.

        :param server_name: The MCP server name for error messages,
            e.g. ``"github"``.
        :raises McpServerDisabledError: If the breaker is OPEN.
        """
        if self._tripped_at is None:
            return
        elapsed = time.monotonic() - self._tripped_at
        if elapsed < self.cooldown_seconds:
            raise McpServerDisabledError(
                server_name=server_name,
                consecutive_failures=self._consecutive_failures,
                cooldown_remaining=self.cooldown_seconds - elapsed,
            )
        # Half-open: cooldown elapsed, allow exactly one probe.
        # Clear _tripped_at so concurrent callers see CLOSED and
        # don't also enter the probe path. If the probe fails,
        # record_failure() will re-trip the breaker.
        self._tripped_at = None

    def record_success(self) -> None:
        """
        Reset the breaker after a successful call.

        Clears the failure counter and un-trips the breaker,
        returning to CLOSED state.
        """
        self._consecutive_failures = 0
        self._tripped_at = None

    def record_failure(self, server_name: str) -> None:
        """
        Record a failed call and trip if threshold reached.

        Increments the consecutive failure counter. If the counter
        reaches ``failure_threshold``, trips the breaker by
        recording the current monotonic time.

        :param server_name: The MCP server name for log messages,
            e.g. ``"github"``.
        """
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._tripped_at = time.monotonic()
            _logger.warning(
                "Circuit breaker tripped for MCP server %r after %d consecutive "
                "failures — disabling for %.0fs",
                server_name,
                self._consecutive_failures,
                self.cooldown_seconds,
            )

    @property
    def consecutive_failures(self) -> int:
        """
        Current consecutive failure count.

        :returns: Number of consecutive failures since the last
            success or reset.
        """
        return self._consecutive_failures

    @property
    def is_tripped(self) -> bool:
        """
        Whether the breaker is currently in OPEN state.

        Returns ``True`` only if tripped AND cooldown has not
        elapsed (i.e. not yet half-open).

        :returns: ``True`` if the breaker is open and blocking
            calls.
        """
        if self._tripped_at is None:
            return False
        return (time.monotonic() - self._tripped_at) < self.cooldown_seconds


# Default discovery cache TTL in seconds (5 minutes).
_DEFAULT_CACHE_TTL_SECONDS = 300

# Maximum number of MCP server discovery results to cache.
# Each entry is lightweight (a list of tool definitions), so 64
# is generous for any realistic deployment.
_DEFAULT_CACHE_MAX_SIZE = 64

# Upper bound on ``tools/list`` pages followed for one discovery.
# A paginated server is normally expected to terminate; a server that
# keeps handing back fresh cursors is cut off here with an error rather
# than looping forever. Bounded discovery (which stops at its tool
# target) is widened to its ``discovery_limit`` when that is larger.
_MAX_DISCOVERY_PAGES = 1000

# Module-level discovery cache: bounded LRU with TTL expiration
# (via cachetools.TTLCache). Keyed by a stable server identity
# string (see _cache_key). Survives across ToolManager instances
# so sequential workflow executions against the same agent avoid
# redundant tools/list round-trips.
_discovery_cache: TTLCache[str, list[McpToolDef]] = TTLCache(
    maxsize=_DEFAULT_CACHE_MAX_SIZE,
    ttl=_DEFAULT_CACHE_TTL_SECONDS,
)


def _is_sse_endpoint(url: str) -> bool:
    """
    Whether an HTTP MCP URL points at a legacy SSE endpoint.

    True when the URL path's last segment is ``sse`` (e.g.
    ``http://host/mcp/sse`` or a bare ``/sse``). Such servers speak
    only the legacy SSE transport; the Streamable HTTP client hangs in
    teardown when pointed at them, so :meth:`_open_http_transport`
    routes these straight to the SSE client instead of trying — and
    hanging on — Streamable HTTP first.

    :param url: The configured MCP server URL.
    :returns: ``True`` for an ``…/sse`` path, ``False`` otherwise.
    """
    return urlparse(url).path.rstrip("/").endswith("/sse")


def _mapping_digest(mapping: Mapping[str, str] | None) -> str:
    """
    Digest a possibly-secret str→str mapping for use inside a cache key.

    Order-insensitive: same entries in any insertion order digest
    identically. An empty or ``None`` mapping digests to a stable
    constant so keys stay comparable across processes.

    :param mapping: The env / headers mapping, or ``None``.
    :returns: A short hex digest, e.g. ``"9f86d081884c7d65"``.
    """
    items = sorted((mapping or {}).items())
    payload = json.dumps(items, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _cache_key(config: MCPServerConfig, cwd: Path | None = None) -> str:
    """
    Build a stable cache key for an MCP server config + stdio cwd.

    Invariant: the key contains every config field the SERVER can
    observe — anything that can change what ``tools/list`` returns.
    For stdio that is the spawned command line (``command`` /
    ``args`` / ``cwd``) and the ``env`` overlay; for HTTP it is the
    ``url`` and the request identity (``headers``, and
    ``databricks_profile``, which resolves to an Authorization
    header at connect() time). A server may register different
    tools depending on any of these (an env-gated read-only mode, a
    remote server that scopes tools per principal), and two configs
    differing in one must never share a cached tools/list — the
    second would silently inherit the first's tool surface until
    the TTL expires. Fields the CLIENT applies after the response
    (the ``tools:`` allowlist, ``timeout`` / ``retry``,
    ``description``) stay out so same-server configs keep sharing
    one entry. When adding a config field, decide which side of
    that line it falls on.

    The env / headers maps are folded in as a digest, not verbatim:
    they routinely carry secrets, and cache keys end up in logs.

    :param config: The MCP server configuration.
    :param cwd: Optional stdio subprocess working directory;
        relative ``command`` paths resolve against it.
    :returns: A string suitable as a dict key.
    """
    if config.transport == "stdio":
        args_part = shlex.join(config.args) if config.args else ""
        cwd_part = "" if cwd is None else str(cwd)
        env_part = _mapping_digest(config.env)
        return f"stdio:{config.name}:{config.command}:{args_part}:{cwd_part}:{env_part}"
    headers_part = _mapping_digest(config.headers)
    # databricks_profile resolves to an Authorization header at
    # connect() time, so it is an identity field even though the
    # static ``headers`` map doesn't show it. A profile name is not
    # a secret; keyed verbatim.
    profile_part = config.databricks_profile or ""
    return f"http:{config.name}:{config.url}:{profile_part}:{headers_part}"


def clear_discovery_cache() -> None:
    """
    Clear all cached MCP tool discovery results.

    Useful in tests to ensure a clean state.
    """
    _discovery_cache.clear()


# Transport-level failures worth recording as an unhealthy-connection
# signal. ``httpx.NetworkError`` covers connection reset/refused and
# read/write errors; ``httpx.RemoteProtocolError`` covers the peer
# closing the connection without a complete response. Timeouts are
# deliberately excluded: a slow response is a slow server, not a dead
# transport, and must not make a later request-timeout look retryable.
_RECORDED_TRANSPORT_ERRORS = (httpx.NetworkError, httpx.RemoteProtocolError)

# ``httpx.Request.extensions`` key carrying the tool-call attempt
# serial stamped at request-send time — see
# ``McpServerConnection._stamp_request_serial``.
_CALL_SERIAL_EXTENSION = "omnigent_mcp_call_serial"


class _TransportErrorRecordingStream(httpx.AsyncByteStream):
    """
    Response-body stream that reports network failures out of band.

    The MCP SDK's streamable-HTTP client swallows exceptions raised
    while it reads a response body (``mcp/client/streamable_http.py``:
    the SSE path logs and returns when no resumable event id was seen;
    the JSON path forwards the exception to a message handler that
    drops it by default). A connection reset that lands *after* the
    request was sent therefore leaves the ``ClientSession`` live while
    the pending request can never complete — it later surfaces as a
    request-timeout ``McpError`` indistinguishable from a slow tool.
    Recording the failure at the httpx layer gives
    :func:`_is_dead_session_timeout` an explicit unhealthy-transport
    signal that does not depend on SDK internals. Installed by the
    response event hook in
    :meth:`McpServerConnection._make_recording_httpx_client`.

    :param inner: The wrapped httpx response stream.
    :param on_error: Callback receiving the network failure, e.g.
        :meth:`McpServerConnection._record_transport_error`.
    """

    def __init__(
        self,
        inner: httpx.AsyncByteStream,
        on_error: Callable[[BaseException], None],
    ) -> None:
        self._inner = inner
        self._on_error = on_error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._inner:
                yield chunk
        except _RECORDED_TRANSPORT_ERRORS as exc:
            self._on_error(exc)
            raise

    async def aclose(self) -> None:
        await self._inner.aclose()


@dataclass
class McpServerConnection:
    """
    Manages the lifecycle of a single MCP server connection.

    Uses the HTTP (SSE) transport. On ``connect()``, establishes
    the transport, initializes the MCP session, and discovers
    tools (from cache if fresh, otherwise via ``tools/list``).
    On ``close()``, tears down the session and transport.

    :param config: The MCP server configuration from the agent
        spec, e.g. ``MCPServerConfig(name="github",
        transport="http", url="https://mcp.example.com/sse")``.
    :param cwd: Optional working directory for stdio MCP
        subprocesses. Ignored for HTTP transport.
    """

    config: MCPServerConfig
    cwd: Path | None = None
    # Explicit harness transports must not be inferred from the URL path.
    http_transport: str = "auto"
    # Limited discovery follows pagination without populating the shared full-tool cache.
    discovery_limit: int | None = None
    # Elicitation callback invoked when the MCP server sends
    # ``elicitation/create`` inline during a ``tools/call``.
    # Receives ``(session_id, params)`` and returns an
    # ``ElicitResult``, or ``ErrorData`` when the question never reached
    # the user. When ``None``, inline elicitations are declined by the
    # SDK's default handler.
    elicitation_callback: (
        Callable[[str, ElicitRequestParams], Awaitable[ElicitResult | ErrorData]] | None
    ) = field(default=None, repr=False)
    # Guards concurrent tool calls so ``_active_session_id`` is
    # safe to read in the elicitation handler (which runs on the
    # SDK's receive-loop task, not the caller's task).
    _call_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    # Session id for the in-flight tool call, set under
    # ``_call_lock`` so only one call is active at a time.
    _active_session_id: str | None = field(default=None, init=False, repr=False)
    _session: ClientSession | None = field(default=None, init=False, repr=False)
    # Most recent network-level transport failure, recorded by
    # ``_TransportErrorRecordingTransport``. The MCP SDK can swallow
    # a mid-response network error entirely (leaving ``_session``
    # live while the pending request is doomed to time out), so this
    # is the explicit unhealthy-transport signal that
    # ``_is_dead_session_timeout`` keys retry classification off.
    # Recorded only for POST responses (tool-call traffic, not the
    # SDK's server-initiated GET stream), only when the failure
    # belongs to the current call attempt (see ``_call_serial``),
    # and cleared at the start of every attempt and when a fresh
    # session is established — so the signal is scoped to the
    # attempt whose classification consumes it.
    _transport_error: BaseException | None = field(default=None, init=False, repr=False)
    # Monotonic id of the current tool-call attempt, bumped under
    # ``_call_lock`` at the start of every request the session
    # sends. The SDK never cancels the POST task of a timed-out
    # request, so its response — headers and body alike — can keep
    # arriving and fail long after the call already raised. Every
    # outgoing request is stamped with the serial current when it
    # was SENT (``_stamp_request_serial``), and failures whose
    # stamp no longer matches the current serial are discarded
    # instead of recorded, preventing a stale lingering response
    # from flipping a later genuine slow-tool timeout into a retry.
    _call_serial: int = field(default=0, init=False, repr=False)
    # Long-lived task that owns the transport + session + their
    # AsyncExitStack. Must be the SAME task that runs the stack's
    # ``__aexit__`` — anyio's stdio_client / sse_client cancel
    # scopes (and ClientSession's internal task group) raise
    # "Attempted to exit cancel scope in a different task than it
    # was entered in" otherwise, which is exactly what happens
    # when ``connect()`` and ``close()`` arrive on different
    # ``asyncio.run_coroutine_threadsafe`` invocations of the
    # ``EventLoopThread``. The lifecycle task signals ready via
    # ``_ready_future`` once the session is initialized and tools
    # are discovered, then awaits ``_close_event`` so resources
    # stay alive across ``call_tool`` invocations from sibling
    # tasks.
    _lifecycle_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _close_event: asyncio.Event | None = field(default=None, init=False, repr=False)
    _ready_future: asyncio.Future[list[McpToolDef]] | None = field(
        default=None, init=False, repr=False
    )
    _discovered_tools: list[McpToolDef] = field(default_factory=list, init=False, repr=False)
    # Set by ``_discover_or_use_cache`` when a later ``tools/list`` page
    # failed because an anyio cancel scope killed the request: the
    # transport died with that page, so the lifecycle replaces the
    # session before handing the kept tools to the caller.
    _reopen_after_partial: bool = field(default=False, init=False, repr=False)
    _breaker: _CircuitBreaker = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """
        Initialize the circuit breaker with module-level defaults.
        """
        self._breaker = _CircuitBreaker(
            failure_threshold=_CIRCUIT_BREAKER_THRESHOLD,
            cooldown_seconds=_CIRCUIT_BREAKER_COOLDOWN_SECONDS,
        )

    async def connect(self) -> list[McpToolDef]:
        """
        Establish the MCP connection and discover tools.

        Schedules :meth:`_run_lifecycle` as a long-lived task on
        the running event loop. The lifecycle task opens the
        transport + ClientSession in a single ``async with``
        block, signals ready, then blocks on the close event so
        that resource teardown happens on the same task that
        opened them — required by anyio's cancel-scope identity
        check.

        :returns: List of MCP tool definitions exposed by this
            server (cached or freshly discovered). For unbounded
            discovery, a failure on a later ``tools/list`` page keeps
            the tools collected so far instead of raising.
        :raises Exception: Any failure during transport open,
            session initialize, or first-page tool discovery is
            propagated here via the ready future.
        """
        loop = asyncio.get_running_loop()
        self._ready_future = loop.create_future()
        self._close_event = asyncio.Event()
        self._lifecycle_task = asyncio.create_task(self._run_lifecycle())
        return await self._ready_future

    async def call_tool(
        self,
        name: str,
        # Values are Any because MCP tool arguments are JSON
        # objects with heterogeneous value types (str, int,
        # bool, nested dicts, etc.). Matches the MCP SDK's
        # own ClientSession.call_tool() signature.
        arguments: dict[str, Any],
        session_id: str | None = None,
    ) -> str:
        """
        Invoke a tool on this MCP server.

        Checks the circuit breaker before attempting the call.
        If the breaker is tripped (too many consecutive failures),
        raises :class:`McpServerDisabledError` immediately. On
        success, resets the breaker. On failure (after exhausting
        reconnect retries), records the failure — tripping the
        breaker if the threshold is reached.

        :param name: The tool name as returned by discovery.
        :param arguments: The tool arguments dict (already parsed
            from the LLM's JSON string).
        :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
            Forwarded to ``_invoke_tool`` for inline elicitation
            context. ``None`` when no session is available.
        :returns: A tagged image result or the legacy newline-joined text.
        :raises RuntimeError: If ``connect()`` has not been called.
        :raises McpServerDisabledError: If the circuit breaker is
            tripped.
        """
        if self._session is None:
            raise RuntimeError(
                f"MCP server {self.config.name!r} has no live "
                f"session — call connect() before call_tool()"
            )
        self._breaker.pre_call(self.config.name)
        retry = self.config.retry or _MCP_RECONNECT_DEFAULTS
        try:
            result = await _call_tool_with_reconnect(
                conn=self,
                name=name,
                arguments=arguments,
                retry=retry,
                session_id=session_id,
            )
        except Exception:
            self._breaker.record_failure(self.config.name)
            raise
        self._breaker.record_success()
        return result

    async def _invoke_tool(
        self,
        name: str,
        arguments: dict[str, Any],  # JSON values — see call_tool
        session_id: str | None = None,
    ) -> str:
        """
        Send a single ``tools/call`` request to the MCP session.

        Acquires :attr:`_call_lock` and sets
        :attr:`_active_session_id` for the duration of the call so
        the inline elicitation handler knows which session to
        surface the approval on. The lock serializes concurrent
        calls from different sessions on the same shared connection.

        When the MCP server returns an ``InputRequiredResult``
        (MRTR pattern, ``resultType == "input_required"``), raises
        :class:`McpElicitationRequired` so the caller (runner
        ``/mcp/execute`` → Omnigent server) can surface the elicitation
        to the user and retry with ``inputResponses``.

        :param name: The tool name.
        :param arguments: The tool arguments dict.
        :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
            Set on the connection for the inline elicitation handler.
        :returns: The formatted tool result string.
        :raises McpElicitationRequired: When the MCP server returns
            an ``InputRequiredResult`` requiring user input before
            the tool can execute.
        """
        if self._session is None:
            raise RuntimeError("MCP session not initialized — call connect() first")
        async with self._call_lock:
            self._active_session_id = session_id
            # Scope the unhealthy-transport signal to this attempt:
            # bumping the serial invalidates recordings from any
            # still-lingering response stream of a previous timed-out
            # call, and the fresh slot only accepts failures from
            # responses opened during this attempt.
            self._call_serial += 1
            self._transport_error = None
            try:
                result = await self._session.call_tool(name=name, arguments=arguments)
            finally:
                self._active_session_id = None

        # ── MRTR: detect InputRequiredResult ─────────────────────────
        extras = getattr(result, "model_extra", {}) or {}
        if extras.get("resultType") == "input_required":
            raise McpElicitationRequired(
                input_requests=extras.get("inputRequests") or {},
                request_state=extras.get("requestState", ""),
                tool_name=name,
                arguments=arguments,
            )

        if session_id:
            from omnigent.runner.pr_observer import observe_tool_completion

            await asyncio.to_thread(
                observe_tool_completion,
                session_id,
                tool_name=f"{self.config.name}__{name}",
                arguments=arguments,
                result=result.model_dump(),
                successful=not result.isError,
                source="managed_mcp",
            )
        return _format_call_result(result)

    async def call_tool_with_elicitation(
        self,
        name: str,
        arguments: dict[str, Any],
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
        session_id: str | None = None,
    ) -> str:
        """
        Retry a ``tools/call`` with MRTR ``inputResponses``.

        Called by the Omnigent server after the user has responded to an
        ``InputRequiredResult`` elicitation. Sends a new
        ``tools/call`` with the user's ``inputResponses`` and the
        opaque ``requestState`` per the MCP MRTR spec.

        :param name: The tool name, e.g. ``"get_me"``.
        :param arguments: The original tool arguments dict.
        :param input_responses: The user's responses keyed by
            elicitation id, e.g.
            ``{"eid_1": {"action": "accept",
            "content": {"decision": "allow"}}}``.
        :param request_state: The opaque ``requestState`` from the
            ``InputRequiredResult``. Echoed back verbatim.
        :returns: The formatted tool result string.
        :raises RuntimeError: If ``connect()`` has not been called.
        """
        if self._session is None:
            raise RuntimeError("MCP session not initialized — call connect() first")

        retry_params: dict[str, Any] = {
            "name": name,
            "arguments": arguments,
        }
        if input_responses is not None:
            retry_params["inputResponses"] = input_responses
        if request_state:
            retry_params["requestState"] = request_state

        async with self._call_lock:
            self._active_session_id = session_id
            # Same attempt scoping as _invoke_tool: invalidate stale
            # recordings and start a clean slot for this request.
            self._call_serial += 1
            self._transport_error = None
            try:
                result = await self._session.send_request(
                    ClientRequest(
                        CallToolRequest(
                            params=CallToolRequestParams(**retry_params),
                        )
                    ),
                    CallToolResult,
                )
            finally:
                self._active_session_id = None

        # Multi-round MRTR: the server may return another
        # InputRequiredResult on the retry. Raise so the Omnigent server
        # can surface the next elicitation round.
        extras = getattr(result, "model_extra", {}) or {}
        if extras.get("resultType") == "input_required":
            raise McpElicitationRequired(
                input_requests=extras.get("inputRequests") or {},
                request_state=extras.get("requestState", ""),
                tool_name=name,
                arguments=arguments,
            )
        return _format_call_result(result)

    async def _reconnect(self) -> None:
        """
        Tear down the dead session and open a fresh one.

        Called by ``call_tool()`` after detecting a connection
        error. Does not re-discover tools — the tool list from
        the original ``connect()`` is still valid, but the
        session needs to be live for the next ``call_tool``.

        Same task-identity rule as :meth:`connect` applies: the
        new lifecycle task owns the new transport + session
        end to end.
        """
        await self.close()
        loop = asyncio.get_running_loop()
        self._ready_future = loop.create_future()
        self._close_event = asyncio.Event()
        self._lifecycle_task = asyncio.create_task(self._run_lifecycle())
        await self._ready_future

    async def _run_lifecycle(self) -> None:
        """
        Long-lived task that owns the MCP connection's resources.

        Runs the entire ``open transport → initialize session →
        await close`` sequence inside a single task. The
        ``async with AsyncExitStack()`` block enters anyio's
        stdio_client / sse_client + ClientSession on this task;
        when ``_close_event`` is set, the block exits — and
        anyio's cancel scopes are torn down on the SAME task
        that entered them. That's the invariant we need to
        avoid the "Attempted to exit cancel scope in a
        different task" RuntimeError that fires when the AP
        ToolManager's ``EventLoopThread.run`` schedules
        ``connect()`` and ``close()`` as separate tasks.

        Failure modes are routed through ``_ready_future``:

        - If teardown fails *before* ready is set, the
          exception is propagated to the caller of
          :meth:`connect` (or :meth:`_reconnect`) so they see
          a real error rather than a silently-wedged
          connection.
        - If a steady-state failure occurs *after* ready, it
          is logged here — :meth:`close` already has the
          ``await lifecycle_task`` it needs to surface a
          terminal exception, but a mid-flight teardown error
          shouldn't crash the workflow.
        """
        ready = self._ready_future
        close_event = self._close_event
        # Both invariants are set by the connect / reconnect site
        # immediately before scheduling this task; assert rather
        # than branch so a regression there fails loud here.
        assert ready is not None, "ready future not initialized before lifecycle start"
        assert close_event is not None, "close event not initialized before lifecycle start"
        self._reopen_after_partial = False
        discover = True
        partial_tools: list[McpToolDef] | None = None
        try:
            while True:
                reopen = False
                try:
                    async with AsyncExitStack() as stack:
                        read_stream, write_stream = await self._open_transport(stack)
                        # Session-level read timeout applies to initialize(),
                        # list_tools(), and any call_tool() that doesn't pass
                        # its own per-call timeout. Falls back to the MCP SDK
                        # default (no timeout) when config.timeout is None.
                        session_timeout = (
                            timedelta(seconds=self.config.timeout)
                            if self.config.timeout is not None
                            else None
                        )
                        session = ClientSession(
                            read_stream,
                            write_stream,
                            read_timeout_seconds=session_timeout,
                            elicitation_callback=(
                                self._elicitation_handler
                                if self.elicitation_callback is not None
                                else None
                            ),
                        )
                        await stack.enter_async_context(session)
                        await session.initialize()
                        self._session = session
                        # Fresh transport — drop any unhealthy-transport
                        # signal recorded on the previous connection.
                        self._transport_error = None
                        discovered = (
                            await self._discover_or_use_cache()
                            if discover
                            else self._discovered_tools
                        )
                        if self._reopen_after_partial and not close_event.is_set():
                            # A later tools/list page failed and took the
                            # transport with it. Leave this stack behind and
                            # open a fresh session for the tools that were
                            # kept; they are not listed again.
                            partial_tools = discovered
                            reopen = True
                        else:
                            if not ready.done():
                                ready.set_result(discovered)
                            # Hold transport + session open until close() signals.
                            # All call_tool() invocations during this window run
                            # on sibling tasks, but they only send/receive on
                            # already-open anyio streams — that does not touch
                            # the cancel scopes opened above.
                            await close_event.wait()
                    # ``async with`` exits HERE on this task → cancel scopes
                    # opened by stdio_client / sse_client / ClientSession are
                    # torn down by the same task that entered them. ✓
                    if not reopen:
                        return
                except BaseException as exc:
                    # A real cancellation of this task is honored (shutdown
                    # cancels in-flight connects). A cancel-scope
                    # cancellation is how the SDK's streamable-HTTP task
                    # group reports a failed POST. Anything other than an
                    # Exception (KeyboardInterrupt, SystemExit) propagates.
                    if isinstance(exc, asyncio.CancelledError):
                        if not _is_anyio_cancel_scope_error(exc):
                            raise
                    elif not isinstance(exc, Exception):
                        raise
                    # The crashed transport's stack teardown raises here
                    # (the streamable-HTTP client fails its whole task
                    # group when a POST fails). Only the partial-discovery
                    # reopen may swallow it; anything else propagates.
                    if close_event.is_set() or not (reopen or self._reopen_after_partial):
                        raise
                    reopen = True
                self._reopen_after_partial = False
                self._session = None
                discover = False
                _logger.warning(
                    "MCP server %r: transport failed while listing a later "
                    "tools/list page — reopening a session for the %d tool(s) "
                    "already discovered",
                    self.config.name,
                    len(self._discovered_tools),
                )
        # Lifecycle task: any failure routes to the ready future on
        # startup, or to the logger on steady state. Letting an
        # exception bubble out of the task would leave the ready
        # future never resolved and connect() would hang forever.
        except Exception as exc:
            if not ready.done():
                if partial_tools:
                    # The session could not be reopened, but the tools
                    # listed before the failed page are still the server's
                    # tools. Hand them to the caller and let call_tool
                    # surface the missing session.
                    _logger.warning(
                        "MCP server %r: could not reopen a session after the "
                        "failed tools/list page — keeping the %d tool(s) "
                        "discovered so far",
                        self.config.name,
                        len(partial_tools),
                    )
                    ready.set_result(partial_tools)
                    return
                ready.set_exception(exc)
                return
            _logger.exception(
                "MCP server %r lifecycle task failed during steady state",
                self.config.name,
            )
        finally:
            self._session = None

    async def _discover_or_use_cache(
        self,
    ) -> list[McpToolDef]:
        """
        Return tool definitions from cache or live discovery.

        If the cache is fresh, returns cached definitions without
        calling ``tools/list``. Otherwise performs a live
        ``tools/list`` call and updates the cache. Paginated
        ``tools/list`` responses are followed to the last page, so
        callers see every tool the server exposes, not just the
        first page.

        When ``discovery_limit`` is set, pagination stops as soon
        as that many tools have been collected and the result is
        truncated to the limit; the shared cache is left untouched.

        For unbounded discovery, a failure on a page after the first
        (transport or protocol error) does not discard the server:
        the tools collected so far are kept, a warning is logged, and
        the incomplete list is not cached. A failure on the first page
        still raises, since there is nothing to keep. Bounded
        discovery always raises on a failed page, because its caller
        (the server check in Settings) must not report a partial tool
        list as a healthy server. The pagination loop guards (a
        repeated cursor or exceeding the page bound) still raise in
        both modes.

        Must be called after ``_open_session()`` so that
        ``self._session`` is live.

        :returns: List of MCP tool definitions.
        :raises ValueError: If the server repeats a cursor or keeps
            returning new cursors past the pagination bound.
        """
        cached = self._check_cache() if self.discovery_limit is None else None
        if cached is not None:
            self._discovered_tools = cached
            _logger.debug(
                "MCP server %r: using cached discovery (%d tools)",
                self.config.name,
                len(cached),
            )
            return cached

        if self._session is None:
            raise RuntimeError("MCP session not initialized — call connect() first")
        # Bounded discovery stops as soon as the tool target is met, so
        # the page bound is only reached by a misbehaving server. It is
        # widened for a large explicit limit so the bound never cuts
        # discovery short before the requested tool count.
        max_pages = max(_MAX_DISCOVERY_PAGES, self.discovery_limit or 0)
        tools: list[McpToolDef] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        partial = False
        for _ in range(max_pages):
            try:
                if cursor is None:
                    tools_result = await self._session.list_tools()
                else:
                    tools_result = await self._session.list_tools(cursor=cursor)
                page_tools = list(tools_result.tools)
                next_cursor = tools_result.nextCursor
            except BaseException as exc:
                # A real cancellation of this task is honored (shutdown
                # cancels in-flight connects). A cancel-scope
                # cancellation is not: it is how the SDK's streamable
                # HTTP task group reports a failed POST (see
                # _is_anyio_cancel_scope_error), i.e. a failed page.
                # Exceptions outside the Exception hierarchy propagate.
                if isinstance(exc, asyncio.CancelledError):
                    if not _is_anyio_cancel_scope_error(exc):
                        raise
                elif not isinstance(exc, Exception):
                    raise
                if cursor is None or not tools or self.discovery_limit is not None:
                    # The first page has nothing to fall back to, an
                    # empty partial list is worth no more than the
                    # error, and bounded discovery (the Settings
                    # server check) must surface the failure rather
                    # than report a partial tool list as a healthy
                    # server.
                    raise
                partial = True
                if _is_dead_transport_failure(exc):
                    # The page failure killed the transport. The
                    # lifecycle task sees this flag, replaces the
                    # session, and hands the kept tools to the caller.
                    self._reopen_after_partial = True
                _logger.warning(
                    "MCP server %r: tools/list failed after cursor %r — keeping "
                    "the %d tool(s) discovered so far",
                    self.config.name,
                    cursor,
                    len(tools),
                    exc_info=exc,
                )
                break
            tools.extend(page_tools)
            if self.discovery_limit is not None and len(tools) >= self.discovery_limit:
                break
            cursor = next_cursor
            if not cursor:
                break
            if cursor in seen_cursors:
                raise ValueError("MCP discovery repeated a cursor")
            seen_cursors.add(cursor)
        else:
            raise ValueError(f"MCP discovery exceeded the pagination limit ({max_pages} pages)")
        if self.discovery_limit is not None:
            tools = tools[: self.discovery_limit]
        elif not partial:
            self._update_cache(tools)
        self._discovered_tools = tools
        _logger.info(
            "MCP server %r: discovered %d tool(s)",
            self.config.name,
            len(tools),
        )
        return tools

    async def close(self) -> None:
        """
        Tear down the MCP session and transport.

        Signals the lifecycle task to exit its
        ``async with AsyncExitStack`` block, then awaits the
        task's completion so resource teardown is observable
        from the caller. Safe to call multiple times or if
        :meth:`connect` was never called.
        """
        if self._close_event is not None:
            self._close_event.set()
        task = self._lifecycle_task
        if task is not None and not task.done():
            # Logged inside ``_run_lifecycle``; caller (RunnerMcpManager.shutdown)
            # only cares that close() ran to completion.
            with suppress(Exception):
                await task
        self._lifecycle_task = None
        self._close_event = None
        self._ready_future = None
        self._session = None

    def _check_cache(self) -> list[McpToolDef] | None:
        """
        Return cached discovery if still fresh, else ``None``.

        TTLCache handles expiry internally — ``get()`` returns
        ``None`` for expired or absent entries.

        :returns: Cached tool list or ``None`` if expired or
            absent.
        """
        key = _cache_key(self.config, self.cwd)
        # TTLCache lacks type stubs, so .get() returns Any.
        result: list[McpToolDef] | None = _discovery_cache.get(key)
        return result

    def _update_cache(self, tools: list[McpToolDef]) -> None:
        """
        Store discovery results in the module-level cache.

        TTLCache tracks insertion time internally and evicts
        entries after the configured TTL.

        :param tools: The freshly discovered tool definitions.
        """
        key = _cache_key(self.config, self.cwd)
        _discovery_cache[key] = tools

    def _record_transport_error(self, exc: BaseException) -> None:
        """
        Record *exc* as this connection's unhealthy-transport signal.

        Called from the httpx layer
        (:class:`_TransportErrorRecordingTransport`) when a request or
        its response stream fails with a network error. Consumed by
        :func:`_is_dead_session_timeout` to classify a subsequent
        request-timeout ``McpError`` as a dead connection worth a
        reconnect-retry.

        :param exc: The network-level failure, e.g.
            ``httpx.ReadError("connection reset by peer")``.
        """
        _logger.debug(
            "MCP server %r: network-level transport failure recorded: %s",
            self.config.name,
            exc,
        )
        self._transport_error = exc

    async def _stamp_request_serial(self, request: httpx.Request) -> None:
        """
        httpx request event hook binding the attempt token at send.

        Stamps the current call-attempt serial onto the outgoing
        request. The stamp must be taken at request-*send* time, not
        when response headers arrive: the SDK runs every POST as a
        detached task it never cancels, so a timed-out call's
        response headers can arrive only after a later attempt has
        started — a header-arrival token would then carry the later
        attempt's serial and misattribute the stale failure to it.
        The send itself happens promptly while the issuing attempt
        is current (``_call_lock`` is held and the caller yields to
        the POST task immediately after enqueueing the request).

        :param request: The request about to be sent.
        """
        request.extensions[_CALL_SERIAL_EXTENSION] = self._call_serial

    async def _record_response_stream(self, response: httpx.Response) -> None:
        """
        httpx response event hook installing the failure recorder.

        Wraps the response body of every client POST in
        :class:`_TransportErrorRecordingStream` — tool calls, but
        also ``initialize``/discovery requests, which is harmless
        because those run outside any attempt window and the slot is
        reset when a session is established. The SDK's
        server-initiated GET stream is deliberately not wrapped: its
        reconnect flaps are unrelated to any in-flight tool call and
        must not flip a genuine slow-tool timeout into a retry.

        Failures are attributed to the attempt whose serial was
        stamped on the request at send time
        (:meth:`_stamp_request_serial`); a failure from a request
        sent by a superseded attempt is discarded rather than
        recorded, so a lingering response of a timed-out call cannot
        taint a later call's timeout classification.

        :param response: The response whose body is about to be read.
        """
        if response.request.method != "POST":
            return
        stream = response.stream
        if not isinstance(stream, httpx.AsyncByteStream):  # pragma: no cover
            return
        sent_serial = response.request.extensions.get(_CALL_SERIAL_EXTENSION)

        def on_error(exc: BaseException) -> None:
            if sent_serial == self._call_serial:
                self._record_transport_error(exc)
            else:
                _logger.debug(
                    "MCP server %r: discarding transport failure from a "
                    "superseded call attempt: %s",
                    self.config.name,
                    exc,
                )

        response.stream = _TransportErrorRecordingStream(stream, on_error)

    def _make_recording_httpx_client(
        self,
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        """
        Build an httpx client that records network failures.

        Drop-in ``httpx_client_factory`` for the SDK's HTTP
        transports. Mirrors the defaults of the SDK's
        ``create_mcp_http_client`` (``follow_redirects=True``,
        30s/300s timeouts when none are supplied) and installs a
        response event hook so mid-response network failures the SDK
        swallows still surface through :attr:`_transport_error`.

        The recorder is a response hook rather than a custom
        ``transport=`` on purpose: httpx only mounts
        ``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY`` environment
        proxies when no explicit transport is supplied
        (``allow_env_proxies = trust_env and transport is None``,
        httpx 0.28 ``_client.py``), and MCP servers behind an egress
        proxy must keep working exactly as with the SDK's default
        client.

        :param headers: Headers forwarded by the SDK transport.
        :param timeout: Timeout forwarded by the SDK transport.
        :param auth: Auth forwarded by the SDK transport.
        :returns: A configured ``httpx.AsyncClient``.
        """
        return httpx.AsyncClient(
            follow_redirects=True,
            timeout=(timeout if timeout is not None else httpx.Timeout(30.0, read=300.0)),
            headers=headers,
            auth=auth,
            event_hooks={
                "request": [self._stamp_request_serial],
                "response": [self._record_response_stream],
            },
        )

    async def _open_transport(
        self,
        stack: AsyncExitStack,
    ) -> tuple[_ReadStream, _WriteStream]:
        """
        Open the MCP transport — HTTP (SSE) or stdio subprocess.

        The transport's async context is registered on the
        caller's exit stack so it gets torn down by the same
        task that opened it. Dispatches on
        :attr:`MCPServerConfig.transport`.

        :param stack: The lifecycle task's exit stack —
            transports register here so their cancel scopes
            unwind on the lifecycle task's exit, not on
            :meth:`close`'s caller task.
        :returns: A ``(read_stream, write_stream)`` tuple of
            anyio memory object streams parameterized over
            ``SessionMessage``.
        """
        if self.config.transport == "stdio":
            return await self._open_stdio_transport(stack)
        return await self._open_http_transport(stack)

    async def _open_http_transport(
        self,
        stack: AsyncExitStack,
    ) -> tuple[_ReadStream, _WriteStream]:
        """
        Open an HTTP MCP transport — Streamable HTTP or legacy SSE.

        URLs whose path ends in ``/sse`` are routed straight to the
        legacy SSE client (see :func:`_is_sse_endpoint`), since the
        Streamable HTTP client hangs in teardown against SSE-only
        servers. Otherwise tries the Streamable HTTP transport first
        (the current MCP spec default, used by Databricks MCP gateways
        and newer servers) and falls back to legacy SSE if the
        Streamable HTTP handshake fails, so older servers still work.

        :param stack: The lifecycle task's exit stack.
        :returns: A ``(read_stream, write_stream)`` tuple of
            anyio memory object streams parameterized over
            ``SessionMessage``.
        """
        if self.config.url is None:
            # Validator prevents this at spec-load time; the assert
            # is a belt-and-suspenders check for programmatic
            # MCPServerConfig construction paths that skip the
            # validator.
            raise RuntimeError(
                f"MCP server {self.config.name!r} transport='http' but url is None — "
                "validator should have caught this"
            )
        timeout = self.config.timeout
        headers = self._resolve_http_headers()
        if self.http_transport == "sse" or (
            self.http_transport == "auto" and _is_sse_endpoint(self.config.url)
        ):
            # Legacy-SSE servers (e.g. crawl4ai's /mcp/sse) hang the
            # Streamable HTTP client in teardown, which would block the
            # except-clause SSE fallback below from ever running. Route
            # straight to SSE.
            #
            # Note: this routing is one-way and purely path-based, not
            # capability-based. A server that speaks Streamable HTTP but
            # happens to live at a /sse path is sent only to the SSE
            # client, with no reverse fallback to Streamable HTTP. That
            # is the intended trade-off: it matches the /sse convention
            # and avoiding the teardown hang takes priority over covering
            # a misnamed-endpoint case that is not known to occur.
            return await self._open_sse_transport(stack, timeout, headers)
        if self.http_transport == "streamable-http":
            return await self._open_streamable_http_transport(stack, timeout, headers)
        try:
            return await self._open_streamable_http_transport(stack, timeout, headers)
        except Exception as exc:
            _logger.debug(
                "Streamable HTTP failed for %s (%s), falling back to SSE",
                self.config.name,
                exc,
            )
            return await self._open_sse_transport(stack, timeout, headers)

    def _resolve_http_headers(self) -> dict[str, str] | None:
        """
        Build the HTTP headers for the MCP connection.

        Merges explicit ``headers`` from the config with a
        Databricks OAuth token when ``databricks_profile`` is set.
        The token is resolved fresh on each call so reconnects
        pick up rotated credentials.

        :returns: Merged headers dict, or ``None`` if no headers
            are needed (empty config headers and no profile).
        """
        merged = dict(self.config.headers) if self.config.headers else {}
        if self.config.databricks_profile is not None:
            token = _resolve_databricks_token(self.config.databricks_profile)
            # Explicit Authorization header wins — don't overwrite.
            merged.setdefault("Authorization", f"Bearer {token}")
        return merged or None

    async def _open_streamable_http_transport(
        self,
        stack: AsyncExitStack,
        timeout: int | None,
        headers: dict[str, str] | None,
    ) -> tuple[_ReadStream, _WriteStream]:
        """
        Open a Streamable HTTP MCP transport.

        Uses the ``streamablehttp_client`` from the MCP SDK, which
        sends JSON-RPC over HTTP POST with optional SSE streaming
        for server-initiated messages.

        :param stack: The lifecycle task's exit stack.
        :param timeout: Per-server timeout in seconds, or ``None``
            for SDK defaults.
        :param headers: Resolved HTTP headers (may include a
            Databricks bearer token), or ``None``.
        :returns: A ``(read_stream, write_stream)`` tuple.
        """
        assert self.config.url is not None
        read_stream, write_stream, _get_session_id = await stack.enter_async_context(
            streamablehttp_client(
                url=self.config.url,
                headers=headers,
                timeout=float(timeout) if timeout is not None else 30,
                sse_read_timeout=float(timeout) if timeout is not None else 300,
                # Record response-stream network failures the SDK
                # would otherwise swallow — see _is_dead_session_timeout.
                httpx_client_factory=self._make_recording_httpx_client,
            )
        )
        return read_stream, write_stream

    async def _open_sse_transport(
        self,
        stack: AsyncExitStack,
        timeout: int | None,
        headers: dict[str, str] | None,
    ) -> tuple[_ReadStream, _WriteStream]:
        """
        Open a legacy SSE MCP transport.

        Falls back here when the server does not support Streamable
        HTTP (e.g. older MCP servers that only speak SSE).

        :param stack: The lifecycle task's exit stack.
        :param timeout: Per-server timeout in seconds, or ``None``
            for SDK defaults.
        :param headers: Resolved HTTP headers (may include a
            Databricks bearer token), or ``None``.
        :returns: A ``(read_stream, write_stream)`` tuple.
        """
        assert self.config.url is not None
        read_stream, write_stream = await stack.enter_async_context(
            sse_client(
                url=self.config.url,
                headers=headers,
                # MCP SDK default: 5s for initial HTTP connection handshake.
                timeout=float(timeout) if timeout is not None else 5,
                # MCP SDK default: 300s (5 min) for SSE event read.
                sse_read_timeout=float(timeout) if timeout is not None else 300,
                # Record response-stream network failures the SDK
                # would otherwise swallow — see _is_dead_session_timeout.
                httpx_client_factory=self._make_recording_httpx_client,
            )
        )
        return read_stream, write_stream

    async def _open_stdio_transport(
        self,
        stack: AsyncExitStack,
    ) -> tuple[_ReadStream, _WriteStream]:
        """
        Open a stdio MCP transport — spawns the MCP server as a
        subprocess directly.

        The command runs unwrapped. Step 7 of the harness contract
        migration removed the ``srt`` sandbox wrap that previously
        gated this spawn: srt's default policy blocks outbound
        network (which every useful MCP server needs to reach its
        backend), so ``sandbox: true`` consistently produced silent
        hangs on the first ``tool/call``. Inner-stack stdio MCPs
        have always spawned without sandboxing
        (``omnigent/inner/mcp_tools.py``); Omnigent now matches that
        baseline. Per-MCP sandboxing — if reintroduced — should
        flow through the ``omnigent/environments/`` primitive
        with explicit outbound-host allowlists, not srt-defaults.

        :param stack: The lifecycle task's exit stack.
        :returns: A ``(read_stream, write_stream)`` tuple of
            anyio memory object streams parameterized over
            ``SessionMessage``.
        :raises RuntimeError: If ``command`` is None (programmatic
            construction path that bypassed the validator).
        """
        if self.config.command is None:
            # Validator prevents this at spec-load time; the assert
            # is a belt-and-suspenders check for programmatic
            # MCPServerConfig construction paths that skip the
            # validator.
            raise RuntimeError(
                f"MCP server {self.config.name!r} transport='stdio' but command is "
                "None — validator should have caught this"
            )
        params = StdioServerParameters(
            command=self.config.command,
            args=list(self.config.args),
            cwd=self.cwd,
            # ``env=None`` inherits the SDK's ``get_default_environment``
            # allowlist (no runner-auth secret). The ``config.env`` branch
            # overlays author-declared vars (e.g. ``GITHUB_TOKEN``) on the
            # full parent env, so strip the runner tunnel binding token
            # first: an MCP server command is spec-author code.
            env=(strip_runner_auth_secrets(os.environ) | self.config.env)
            if self.config.env
            else None,
        )
        read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
        return read_stream, write_stream

    async def _elicitation_handler(
        self,
        context: Any,
        params: ElicitRequestParams,
    ) -> ElicitResult | ErrorData:
        """
        MCP SDK elicitation callback for inline ``elicitation/create``.

        Called by the SDK's receive-loop task when the MCP server
        sends ``elicitation/create`` during a ``tools/call``.
        Delegates to :attr:`elicitation_callback` with the session
        id from :attr:`_active_session_id` (set under
        :attr:`_call_lock` by ``_invoke_tool``).

        :param context: MCP SDK ``RequestContext`` (unused).
        :param params: Elicitation params from the server.
        :returns: User verdict as an :class:`ElicitResult`, or ``ErrorData``
            when the question never reached the user.
        """
        del context
        session_id = self._active_session_id
        if session_id is None or self.elicitation_callback is None:
            _logger.warning(
                "MCP server %r: elicitation/create received but no "
                "session context or callback — declining",
                self.config.name,
            )
            return ElicitResult(action="decline")
        return await self.elicitation_callback(session_id, params)


# JSON Schema keywords that LLM providers either reject outright
# or handle inconsistently. Presence of these in an MCP tool's
# inputSchema does not block registration, but operators should
# know the tool may produce API errors at call time.
_PROBLEMATIC_SCHEMA_KEYWORDS = frozenset(
    {
        # $ref with sibling properties — OpenAI ignores siblings,
        # Anthropic rejects the combination.
        "$ref",
        # oneOf — OpenAI rejects in nested contexts (must use anyOf).
        "oneOf",
        # allOf with $ref — Anthropic rejects the combination.
        "allOf",
    }
)


def _normalize_input_schema(
    schema: dict[str, Any] | None,
    tool_name: str,
) -> dict[str, Any]:
    """
    Normalize an MCP ``inputSchema`` for LLM consumption.

    MCP allows schemas that LLM providers reject. This function
    applies the minimum transformations needed to avoid the most
    common real-world failures, following the approach used by
    the OpenAI Agents Python SDK:

    1. **Missing or None schema** → default to
       ``{"type": "object", "properties": {}}``. Many MCP tools
       (especially no-arg tools) omit ``inputSchema`` entirely.
    2. **Missing ``properties`` key** → inject ``"properties": {}``.
       MCP spec allows ``{"type": "object"}`` without
       ``properties``, but OpenAI rejects it (see
       openai/openai-agents-python#449).
    3. **Problematic keywords** (``$ref``, ``oneOf``, ``allOf``) →
       log a warning. We don't attempt to transform these because
       inlining ``$ref`` and converting ``oneOf`` → ``anyOf`` is
       complex and lossy. Operators see the warning and can fix
       the MCP server's schema.

    :param schema: The raw ``inputSchema`` dict from the MCP tool
        definition, or ``None`` if the tool has no parameters.
    :param tool_name: Tool name for log messages, e.g.
        ``"list_directory"``.
    :returns: A normalized schema dict safe for OpenAI/Anthropic.
    """
    if schema is None:
        return {"type": "object", "properties": {}}

    # MCP allows {"type": "object"} with no properties key.
    # OpenAI requires "properties" to be present, even if empty.
    if schema.get("type") == "object" and "properties" not in schema:
        schema = {**schema, "properties": {}}

    _warn_problematic_keywords(schema, tool_name)
    return schema


def _warn_problematic_keywords(
    schema: dict[str, Any],
    tool_name: str,
) -> None:
    """
    Log warnings for JSON Schema keywords that LLM providers
    handle poorly or reject.

    Walks the schema tree (objects, arrays, anyOf/oneOf/allOf
    branches, and $defs) to find problematic keywords at any
    nesting depth.

    :param schema: The input schema dict to inspect.
    :param tool_name: Tool name for log messages.
    """
    found = _collect_problematic_keywords(schema)
    for keyword in sorted(found):
        _logger.warning(
            "MCP tool %r schema contains %r which some LLM "
            "providers reject or handle inconsistently — "
            "the tool may fail at call time",
            tool_name,
            keyword,
        )


def _collect_problematic_keywords(
    schema: dict[str, Any],
) -> set[str]:
    """
    Recursively collect problematic JSON Schema keywords from
    a schema tree.

    :param schema: A JSON Schema dict node to inspect.
    :returns: Set of problematic keyword strings found anywhere
        in the schema tree.
    """
    found: set[str] = set()
    found.update(kw for kw in _PROBLEMATIC_SCHEMA_KEYWORDS if kw in schema)

    # Recurse into object properties.
    for prop_schema in schema.get("properties", {}).values():
        if isinstance(prop_schema, dict):
            found.update(_collect_problematic_keywords(prop_schema))

    # Recurse into array items.
    items = schema.get("items")
    if isinstance(items, dict):
        found.update(_collect_problematic_keywords(items))

    # Recurse into composition keywords (anyOf, oneOf, allOf).
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(keyword, []):
            if isinstance(branch, dict):
                found.update(_collect_problematic_keywords(branch))

    # Recurse into $defs / definitions.
    for defs_key in ("$defs", "definitions"):
        for def_schema in schema.get(defs_key, {}).values():
            if isinstance(def_schema, dict):
                found.update(_collect_problematic_keywords(def_schema))

    return found


# Exception types that indicate a dead/broken connection
# rather than a legitimate tool error. These are worth
# retrying after a reconnect. ``httpx.NetworkError`` (connection
# reset/refused, read/write errors) mirrors the LLM retry path's
# transient classification in ``omnigent/runtime/llm_retry.py``.
_CONNECTION_ERROR_TYPES = (
    EOFError,
    BrokenPipeError,
    ConnectionError,
    OSError,
    httpx.NetworkError,
    # Peer closed the connection without a complete response. Usually
    # swallowed inside the SDK and surfaced through the recorded
    # transport-error 408 path instead, but retried here too if it
    # ever propagates directly.
    httpx.RemoteProtocolError,
)


# The streamable-HTTP transport reports a dead server-side session as
# ``ErrorData(code=32600, message="Session terminated")`` (mcp 1.29.0,
# mcp/client/streamable_http.py). The code is an upstream typo of JSON-RPC's
# invalid-request ``-32600`` -- positive 32600 is not in the specification --
# so match on both the code and the message: the SDK could fix the sign of the
# code at any time, and the message is what the session-lost path emits.
_SESSION_TERMINATED_CODE = 32600
_SESSION_TERMINATED_MESSAGE = "session terminated"


def _is_connection_error(exc: BaseException) -> bool:
    """
    Determine if an exception indicates a dead MCP connection.

    Returns ``True`` for transport-level failures (broken pipe,
    EOF, connection reset) and MCP-level connection-closed
    errors, including the streamable-HTTP transport's
    ``Session terminated`` (32600) raised when the server no longer
    knows the session id (e.g. it restarted). Returns ``False`` for
    tool-level errors (invalid args, tool not found) which should not
    trigger a reconnect.

    :param exc: The exception to classify.
    :returns: ``True`` if the error is connection-related.
    """
    if isinstance(exc, _CONNECTION_ERROR_TYPES):
        return True
    if isinstance(exc, McpError):
        if exc.error.code == CONNECTION_CLOSED:
            return True
        return exc.error.code == _SESSION_TERMINATED_CODE or (
            isinstance(exc.error.message, str)
            and exc.error.message.strip().lower() == _SESSION_TERMINATED_MESSAGE
        )
    return False


# The MCP SDK surfaces a request whose response never arrives as an
# ``McpError`` with ``code=httpx.codes.REQUEST_TIMEOUT`` (408). When
# the transport died mid-call, the response can never arrive, so a
# dead connection surfaces as this timeout while the underlying
# network error is swallowed by the lifecycle task.
_REQUEST_TIMEOUT_CODE = int(httpx.codes.REQUEST_TIMEOUT)


# The message anyio gives the ``CancelledError`` it delivers to a task
# in a cancelled cancel scope. ``mcp`` only requires anyio>=4.5, and
# the wording changed between anyio releases, so both spellings are
# matched. A task cancelled by its owner carries no such message.
_ANYIO_CANCEL_SCOPE_PREFIXES = (
    "Cancelled via cancel scope ",
    "Cancelled by cancel scope ",
)


def _is_anyio_cancel_scope_error(exc: BaseException) -> bool:
    """
    Whether *exc* is anyio's cancel-scope cancellation rather than a
    real cancellation of the task.

    anyio delivers a cancelled cancel scope as ``CancelledError``
    whose args message names the scope (sometimes wrapped, with the
    original in ``__context__``). A task cancelled by its owner (the
    runner shutting down an in-flight connect) gets the same class
    with no message. anyio itself uses this message when deciding
    whether a cancellation may be swallowed, so the same check is
    applied here.

    :param exc: The cancellation to classify.
    :returns: ``True`` for an anyio cancel-scope cancellation.
    """
    current: BaseException | None = exc
    while isinstance(current, asyncio.CancelledError):
        if current.args and isinstance(current.args[0], str):
            message = current.args[0]
            if message.startswith(_ANYIO_CANCEL_SCOPE_PREFIXES):
                return True
        current = current.__context__
    return False


def _is_dead_transport_failure(exc: BaseException) -> bool:
    """
    Whether a failed ``tools/list`` page likely took the transport
    down with it.

    A JSON-RPC error response (an ``McpError`` that is not a
    connection error) arrives on a live session and leaves it usable.
    Everything else — an anyio cancel-scope cancellation from the
    streamable-HTTP client's task group, a transport exception, a
    malformed response — can leave the session dead, so the lifecycle
    opens a fresh session for the tools collected so far.

    :param exc: The exception a later ``tools/list`` page raised.
    :returns: ``True`` when the session should be reopened.
    """
    if isinstance(exc, McpError):
        return _is_connection_error(exc) or exc.error.code == _REQUEST_TIMEOUT_CODE
    return True


def _is_dead_session_timeout(exc: BaseException, conn: McpServerConnection) -> bool:
    """
    Detect a request timeout caused by a dead transport.

    A transient network failure mid-call (connection reset, brief
    refusal window) kills the transport's lifecycle task; the
    in-flight request then never receives a response and surfaces
    as the SDK's request-timeout ``McpError`` instead of the
    underlying network error. Distinguish that from a live-but-slow
    server by two explicit signals, either of which classifies the
    timeout as a connection failure worth a reconnect-retry:

    - The lifecycle task died and cleared ``_session`` (e.g. the
      transport task group crashed on a pre-response failure).
    - A network-level failure was recorded at the httpx layer
      (``_transport_error``). This is the common production shape:
      with the locked MCP SDK, a reset that lands *after* the
      request was sent is swallowed inside the streamable-HTTP
      client (the SSE response path logs and returns without a
      resumable event id; the JSON path forwards the exception to a
      message handler that drops it by default), so the lifecycle
      task stays alive and ``_session`` stays live while the
      pending request can never complete.

    A timeout with a live session and a clean transport is a
    genuine tool timeout and must not be retried — MCP tools are
    not guaranteed idempotent.

    Two caveats, both deliberate:

    - Retrying the recorded-error branch is at-least-once delivery:
      the response was lost after the server may have fully executed
      the tool, so the retry can re-execute it. This matches the
      existing ``_is_connection_error`` mid-call reconnect semantics
      and is the standard network-retry trade-off.
    - Detecting the swallowed case relies on the session read
      timeout (``MCPServerConfig.timeout``): without one the SDK
      never raises the 408 and a swallowed reset hangs the pending
      request — pre-existing behavior this fix does not change.

    :param exc: The exception raised by the tool invocation.
    :param conn: The connection the invocation ran on.
    :returns: ``True`` if the timeout is attributable to a dead
        transport.
    """
    if not isinstance(exc, McpError):
        return False
    if exc.error.code != _REQUEST_TIMEOUT_CODE:
        return False
    return conn._session is None or conn._transport_error is not None


def _backoff_delay(attempt: int, retry: RetryPolicy) -> float:
    """
    Compute the backoff delay for a reconnect attempt.

    Delegates to :meth:`RetryPolicy.compute_backoff_delay` which
    handles the exponential shape, ``backoff_max_s`` cap, and
    optional jitter.

    :param attempt: Zero-based retry index (0 = first retry).
    :param retry: Retry policy with backoff parameters.
    :returns: Sleep duration in seconds.
    """
    return retry.compute_backoff_delay(retry_index=attempt + 1)


async def _sleep(seconds: float) -> None:
    """
    Indirection point for the reconnect backoff sleep.

    Exists so tests can stub the retry delay without patching
    ``asyncio.sleep`` globally (patching ``omnigent.tools.mcp.asyncio.sleep``
    walks the dotted path into the real ``asyncio`` module singleton
    and leaks the mock into every other test in the process).

    :param seconds: Delay in seconds.
    """
    await asyncio.sleep(seconds)


async def _call_tool_with_reconnect(
    conn: McpServerConnection,
    name: str,
    arguments: dict[str, Any],  # JSON values — see call_tool
    retry: RetryPolicy,
    session_id: str | None = None,
) -> str:
    """
    Invoke a tool, reconnecting with backoff on connection errors.

    On a connection-level failure (dead transport, server crash),
    reconnects and retries up to ``retry.max_retries`` times with
    exponential backoff. Permanent errors (invalid args, tool not
    found) are raised immediately without retrying.

    :param conn: The MCP server connection to invoke on.
    :param name: The tool name as returned by discovery.
    :param arguments: The tool arguments dict.
    :param retry: Retry policy controlling max attempts, backoff
        base, and backoff cap.
    :param session_id: Omnigent session id forwarded to
        ``_invoke_tool`` for inline elicitation context.
    :returns: The formatted tool result string.
    """
    last_exc: Exception | None = None
    total_tries = retry.max_retries + 1
    needs_reconnect = False

    for attempt in range(total_tries):
        try:
            # Reconnect first when the previous attempt broke the
            # session. Inside the try so a reconnect that fails on a
            # still-recovering network is itself classified and
            # retried on the next attempt instead of aborting the
            # whole call.
            if needs_reconnect:
                await conn._reconnect()
                needs_reconnect = False
            return await conn._invoke_tool(name, arguments, session_id=session_id)
        except Exception as exc:
            if not (_is_connection_error(exc) or _is_dead_session_timeout(exc, conn)):
                raise
            last_exc = exc
            needs_reconnect = True
            # Last attempt — don't reconnect, just raise.
            if attempt + 1 >= total_tries:
                break
            delay = _backoff_delay(attempt, retry)
            _logger.warning(
                "MCP server %r: connection lost during tool call "
                "%r (attempt %d/%d), reconnecting in %.1fs",
                conn.config.name,
                name,
                attempt + 1,
                total_tries,
                delay,
                exc_info=True,
                extra={
                    "session_id": session_id,
                    "event_name": "mcp_tool_reconnect",
                    "attributes": {
                        "transport_error_type": (
                            type(conn._transport_error).__name__
                            if conn._transport_error is not None
                            else None
                        ),
                    },
                },
            )
            await _sleep(delay)

    # All attempts exhausted — re-raise the last connection error.
    assert last_exc is not None
    raise last_exc


def _format_call_result(result: CallToolResult) -> str:
    """
    Convert an MCP ``CallToolResult`` to a plain string.

    Image results use a tagged envelope so terminal adapters can restore
    native image blocks. Other results retain the joined text format and
    the ``"Error: "`` prefix on failure.

    :param result: The ``CallToolResult`` from
        ``session.call_tool()``.
    :returns: A string representation of the tool result.
        Returns ``"(empty response)"`` when the server sends no
        content blocks.
    """
    content = []
    legacy_parts: list[str] = []
    has_image = False
    for block in result.content:
        canonical = (
            native_image_payload(block.data, block.mimeType)
            if isinstance(block, ImageContent)
            else None
        )
        if canonical is not None:
            # Claude's bundled MCP schema takes optional fields as absent, not
            # null, so unset ``annotations``/``meta`` must be omitted rather
            # than serialized as ``null``.
            content.append({**block.model_dump(mode="json", exclude_none=True), "data": canonical})
            has_image = True
        else:
            text = _format_content_block(block)
            legacy_parts.append(text)
            content.append(
                block.model_dump(mode="json", exclude_none=True)
                if isinstance(block, ImageContent)
                and block.data
                and block.mimeType.startswith("image/")
                else {"type": "text", "text": text}
            )
    if has_image:
        return encode_mcp_image_result(content, is_error=bool(result.isError))
    joined = "\n".join(legacy_parts)
    if not joined:
        joined = "(empty response)"
    if result.isError:
        return f"Error: {joined}"
    return joined


def _format_content_block(block: ContentBlock) -> str:
    """
    Convert a single MCP content block to a string.

    Returns ``.text`` for ``TextContent`` (the most common case).
    For non-text types (``ImageContent``, ``AudioContent``,
    ``EmbeddedResource``, ``ResourceLink``), serializes the full
    Pydantic model to JSON.

    :param block: A content block from ``CallToolResult.content``,
        e.g. ``TextContent(type="text", text="hello")``.
    :returns: A string representation of the block.
    """
    if isinstance(block, TextContent):
        return block.text
    # All ContentBlock variants are Pydantic BaseModels.
    return json.dumps(block.model_dump(mode="json"))
