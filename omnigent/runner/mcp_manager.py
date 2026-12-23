"""Runner-side MCP pool. See ``designs/RUNNER_MCP.md``."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from mcp.types import INTERNAL_ERROR, ElicitRequestParams, ElicitResult, ErrorData
from mcp.types import Tool as McpToolDef

from omnigent.debug_logging import runner_primary_session_id
from omnigent.process_logging import redact_log_text
from omnigent.runner.mcp_metrics import record_connection_outcome
from omnigent.server.feature_flags import host_tool_isolation_enabled, host_tools_isolated_for_spec
from omnigent.spec.types import AgentSpec, MCPServerConfig, RetryPolicy
from omnigent.tools.base import is_valid_tool_name
from omnigent.tools.mcp import McpServerConnection
from omnigent.util.http_retry import wait_out_rate_limits
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger(__name__)


_SCRIPT_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".sh")


def _workspace_relative_stdio_tokens(config: MCPServerConfig, workspace: Path | None) -> list[str]:
    """Stdio MCP command and arguments that name a file or module in the workspace.

    An isolated stdio server starts outside the workspace, so these tokens, such as
    ``.venv/bin/python``, ``server.py`` or ``-m notes_server``, no longer resolve. A bare command
    resolves on ``PATH`` and is never listed, nor is a bare argument that only shares a name with a
    workspace entry, such as ``run`` in ``uv run``.
    """
    if workspace is None:
        return []
    command = getattr(config, "command", None)
    args = [arg for arg in (getattr(config, "args", None) or []) if isinstance(arg, str)]
    refused: list[str] = []
    if isinstance(command, str) and _is_workspace_relative_path(command, workspace):
        refused.append(command)
    package_bin = _npx_package_bin(command, args)
    npx = package_bin is not None
    for index, token in enumerate(args):
        previous = args[index - 1] if index > 0 else None
        # ``--opt=value`` names a path as surely as a positional argument does.
        value = token.split("=", 1)[1] if token.startswith("-") and "=" in token else token
        if (
            _is_workspace_relative_path(value, workspace)
            or _is_workspace_root(value, workspace)
            or (previous == "-m" and _is_workspace_module(token, workspace))
            or _is_workspace_script(value, workspace)
            or (index == package_bin and _is_workspace_node_package(token, workspace))
            or (
                npx
                and _npx_package_option(previous, token)
                and _is_workspace_node_package(value, workspace)
            )
        ):
            refused.append(token)
    return refused


def _npx_package_option(previous: str | None, token: str) -> bool:
    """Whether *token* is the package of npx's ``-p <pkg>`` or ``--package[=<pkg>]``."""
    return previous in ("-p", "--package") or token.startswith("--package=")


def _npx_package_bin(command: object, args: list[str]) -> int | None:
    """Index in *args* of the package ``npx <bin>`` or ``npm exec <bin>`` runs, or ``None``.

    npx runs a bin from the cwd's ``node_modules/.bin`` first; outside the workspace it falls back
    to the registry, which stalls each MCP listing for npm's timeout and then fails.
    """
    if not isinstance(command, str):
        return None
    name = os.path.basename(command)
    start = 0
    if name == "npm":
        if not args or args[0] != "exec":
            return None
        start = 1
    elif name != "npx":
        return None
    for index in range(start, len(args)):
        if args[index] == "--":
            return index + 1 if index + 1 < len(args) else None
        if not args[index].startswith("-"):
            return index
    return None


def _is_workspace_node_package(token: str, workspace: Path) -> bool:
    """Whether npx would have run *token* from the workspace's ``node_modules``.

    Outside the workspace npx fetches it from the registry instead, which stalls each MCP listing
    for npm's timeout and then fails. That covers a bin in ``node_modules/.bin`` and an installed
    package, scoped or not, whose bin may have another name. A pinned ``pkg@version`` asks for the
    registry copy, so it is not refused.
    """
    if not token or token.startswith("-") or "://" in token or os.path.isabs(token):
        return False
    modules = workspace / "node_modules"
    if "/" not in token and (modules / ".bin" / token).exists():
        return True
    scoped = token.startswith("@")
    if "@" in (token[1:] if scoped else token):
        return False
    parts = token.split("/")
    if len(parts) != (2 if scoped else 1) or any(part in ("", ".", "..") for part in parts):
        return False
    return (modules / token / "package.json").is_file()


def _is_workspace_root(token: str, workspace: Path) -> bool:
    if not _is_relative_token(token):
        return False
    with contextlib.suppress(OSError):
        return (workspace / token).resolve() == workspace.resolve()
    return False


def _is_relative_token(token: str) -> bool:
    # npm scoped names (@scope/name) and URLs contain a slash but are not paths.
    return (
        bool(token)
        and not token.startswith(("-", "@"))
        and "://" not in token
        and not os.path.isabs(token)
    )


def _is_workspace_relative_path(token: str, workspace: Path) -> bool:
    if not _is_relative_token(token) or not ("/" in token or os.sep in token):
        return False
    return (workspace / token).exists()


def _is_workspace_script(token: str, workspace: Path) -> bool:
    return (
        _is_relative_token(token)
        and token.endswith(_SCRIPT_SUFFIXES)
        and (workspace / token).is_file()
    )


def _is_workspace_module(name: str, workspace: Path) -> bool:
    if not name or name.startswith("-"):
        return False
    package = workspace / name.replace(".", "/")
    return package.is_dir() or package.with_name(package.name + ".py").is_file()


def _declared_cwd_error(declared: str, workspace: Path | None) -> str | None:
    """Why an operator-declared stdio ``cwd`` cannot be used, or ``None`` when it can.

    The server runs outside the agent sandbox, so its cwd must not be agent-writable. The
    workspace is the write root checked here; other sandbox write grants are not resolved.
    """
    path = Path(declared)
    if not path.is_absolute():
        return f"declared cwd {declared!r} is not an absolute path"
    if not path.is_dir():
        return f"declared cwd {declared!r} is not a directory"
    if workspace is not None:
        resolved = path.resolve()
        root = workspace.resolve()
        if resolved == root or root in resolved.parents:
            return f"declared cwd {declared!r} is inside the agent workspace"
    return None


def _schema_requires_fields(params: ElicitRequestParams) -> bool:
    """
    Whether the server's ``requestedSchema`` names fields it requires.

    A schema with no properties is a bare consent prompt, and one whose
    properties are all optional legally accepts an answer with no content —
    only a non-empty ``required`` list makes an empty accept malformed.

    :param params: The elicitation params from the MCP server.
    :returns: ``True`` when at least one property is required.
    """
    from omnigent.tools._elicitation_schema import schema_requires_fields

    schema = getattr(params, "requestedSchema", None)
    return schema_requires_fields(schema if isinstance(schema, dict) else None)


def _validated_content(
    content: dict[str, str | int | float | bool | list[str] | None] | None,
    params: ElicitRequestParams,
) -> dict[str, str | int | float | bool | list[str] | None] | None:
    """
    Keep answered content only when it fits what the server asked for.

    Delegates to the shared
    :func:`omnigent.tools._elicitation_schema.validate_content_against_schema`.

    :param content: The content the person's verdict carried, or ``None``.
    :param params: The elicitation params from the MCP server.
    :returns: The content when it conforms, otherwise ``None``.
    """
    from omnigent.tools._elicitation_schema import validate_content_against_schema

    schema = getattr(params, "requestedSchema", None)
    return validate_content_against_schema(content, schema if isinstance(schema, dict) else None)


def _build_accept_content(
    params: ElicitRequestParams,
) -> dict[str, str | int | float | bool | list[str] | None] | None:
    """
    Auto-fill ``content`` from ``requestedSchema`` for an accept.

    Delegates to the shared utility in
    :func:`omnigent.tools._elicitation_schema.build_accept_content_from_schema`.

    :param params: The elicitation params from the MCP server.
    :returns: A flat content dict, or ``None``.
    """
    from omnigent.tools._elicitation_schema import build_accept_content_from_schema

    schema = getattr(params, "requestedSchema", None)
    if not schema or not isinstance(schema, dict):
        return None
    return build_accept_content_from_schema(schema)


_POOL_SPEC_CAPACITY = 8
_URL_QUERY_OR_FRAGMENT = re.compile(r"(https?://[^\s?#'\"<>]*)[?#][^\s'\"<>]*")


def _describe_connect_error(exc: BaseException) -> str:
    """Name the connect failure itself, not the MCP client's one-task exception group."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    # Its message quotes the rejected request bytes, which can be a configured header value.
    if isinstance(exc, httpx.LocalProtocolError):
        return "LocalProtocolError: invalid HTTP request; check this server's URL and headers"
    # Its message names the final request URL, which a redirect can give a credential.
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return f"HTTPStatusError: {status} {httpx.codes.get_reason_phrase(status)}".rstrip()
    message = _URL_QUERY_OR_FRAGMENT.sub(r"\1", f"{type(exc).__name__}: {exc}")
    return redact_log_text(message)


@dataclass
class _SharedServerEntry:
    """One live MCP server connection shared by any spec with the same config."""

    server_hash: str
    config: MCPServerConfig
    # Working directory the stdio process starts in, and whether it is the runner-private
    # directory of an isolated spec.
    cwd: Path | None = None
    isolated: bool = False
    # The operator-declared cwd of an isolated agent's server, which must be outside the workspace.
    checks_declared_cwd: bool = False
    # Refused before spawn. The refusal depends only on the config and cwd, which the entry is
    # keyed by, so it isn't retried on every listing.
    refused: bool = False
    connection: McpServerConnection | None = None
    tools: list[McpToolDef] = field(default_factory=list)
    error: str | None = None
    ref_count: int = 0
    connect_task: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


@dataclass
class _SpecServerRef:
    """A spec-specific name/filter pointing at a shared MCP server."""

    config: MCPServerConfig
    server_hash: str
    entry: _SharedServerEntry


@dataclass
class _SpecEntry:
    spec_hash: str
    servers: dict[str, _SpecServerRef] = field(default_factory=dict)
    server_hashes: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class McpSchemasResult:
    """Output of :meth:`RunnerMcpManager.schemas_for`."""

    schemas: list[_JsonObject]
    tool_names: set[str]
    failures: dict[str, str]  # server_name → error message


def compute_spec_hash(configs: list[MCPServerConfig], cwd: Path | None = None) -> str:
    """Stable content hash over ``spec.mcp_servers`` (+ stdio cwd)."""
    payload = json.dumps(
        {
            "cwd": str(cwd) if cwd is not None else None,
            "servers": [
                {
                    "name": c.name,
                    "transport": c.transport,
                    "url": c.url,
                    "headers": dict(c.headers or {}),
                    "databricks_profile": c.databricks_profile,
                    "command": c.command,
                    "args": list(c.args or []),
                    "env": dict(c.env or {}),
                    "tools": list(getattr(c, "tools", None) or []),
                    "timeout": c.timeout,
                    "retry": _retry_payload(c.retry),
                    # Only when declared, so specs without one keep their hash.
                    **({"server_cwd": c.cwd} if getattr(c, "cwd", None) else {}),
                }
                for c in configs
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _retry_payload(retry: RetryPolicy | None) -> object:
    """Return a stable JSON payload for a retry policy."""
    if retry is None:
        return None
    payload: object = json.loads(retry.to_json())
    return payload


def compute_server_hash(
    config: MCPServerConfig, cwd: Path | None = None, *, isolated: bool = False
) -> str:
    """Stable content hash over fields that determine one MCP connection.

    ``name`` and ``tools`` are intentionally excluded: two specs can expose
    the same underlying server with different namespaces or allow-lists while
    sharing one transport/subprocess. ``isolated`` keeps a server whose declared cwd was checked
    for an isolated agent apart from an unchecked one with the same cwd.
    """
    payload = json.dumps(
        {
            **({"isolated": True} if isolated else {}),
            "cwd": str(cwd) if config.transport == "stdio" and cwd is not None else None,
            "transport": config.transport,
            "url": config.url,
            "headers": dict(config.headers or {}),
            "databricks_profile": config.databricks_profile,
            "command": config.command,
            "args": list(config.args or []),
            "env": dict(config.env or {}),
            "timeout": config.timeout,
            "retry": _retry_payload(config.retry),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _mcp_tool_schema(
    server_name: str,
    tool_def: McpToolDef,
    allowed: set[str] | None,
) -> _JsonObject | None:
    """Translate an MCP tool def to an OpenAI function-tool schema with a
    namespaced name; honor *allowed*.

    Tool names are returned as ``{server_name}__{tool_def.name}`` (double
    underscore separator) so tools from different MCP servers never collide,
    even when two servers expose a tool with the same bare name (e.g.
    ``search``).  The caller is responsible for stripping the prefix before
    dispatching to the MCP server (see ``RunnerMcpManager.call_tool``).

    Returns ``None`` when the tool is filtered out by *allowed* or the bare
    tool name is invalid (must match ``^[a-zA-Z0-9_-]{1,256}$``).

    :param server_name: Config name of the MCP server, e.g. ``"github"``.
    :param tool_def: The raw tool definition returned by the MCP server.
    :param allowed: Optional allowlist of **bare** tool names (as declared
        in the spec's ``tools:`` list).  ``None`` means all tools are
        allowed.
    :returns: OpenAI function-tool schema dict with a namespaced ``name``,
        or ``None`` when the tool is filtered or has an invalid bare name.
    """
    from omnigent.tools.mcp import _normalize_input_schema

    bare_name = tool_def.name
    # Check allowed-list and name validity against the bare name, before
    # constructing the namespaced version, so spec authors write plain tool
    # names in their YAML (e.g. ``tools: [search]``, not ``github__search``).
    if allowed is not None and bare_name not in allowed:
        return None
    if not is_valid_tool_name(bare_name):
        _logger.warning(
            "MCP tool %r from server %r has an invalid name "
            "(must match [a-zA-Z0-9_-]{1,256}) — skipping",
            bare_name,
            server_name,
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    # Namespace: ``{server_name}__{bare_name}`` so two servers with a tool
    # named ``search`` produce ``github__search`` and ``glean__search``.
    namespaced_name = f"{server_name}__{bare_name}"
    return {
        "type": "function",
        "name": namespaced_name,
        "description": tool_def.description or "",
        "parameters": _normalize_input_schema(tool_def.inputSchema, namespaced_name),
    }


def _unreachable(reason: str) -> ErrorData:
    """An error for an MCP question that never reached the user.

    A decline would tell the MCP server the user refused, which nobody did.

    :param reason: Why it didn't reach them, e.g. ``"rate limited"``.
    """
    return ErrorData(
        code=INTERNAL_ERROR,
        message=f"Couldn't reach the user: {reason}. The question was not asked; try again later.",
    )


class RunnerMcpManager:
    """Per-runner MCP pool. Async methods run on the runner's loop.

    :param stdio_cwd: Working directory for spawned stdio MCP
        subprocesses. Defaults to ``None`` (subprocess inherits the
        runner's cwd). The CLI passes the user's project root here
        so relative ``command: .venv/bin/python`` resolves correctly
        when the runner itself is launched from a different cwd.
    """

    def __init__(
        self,
        stdio_cwd: Path | None = None,
        server_client: httpx.AsyncClient | None = None,
    ) -> None:
        """
        :param stdio_cwd: Working directory for spawned stdio MCP
            subprocesses: the session workspace. Under
            isolate_host_tool_processes a sandboxed spec's servers start
            in a runner-private directory instead.
        :param server_client: ``httpx.AsyncClient`` pointed at the
            Omnigent server. When provided, inline MCP elicitations are
            surfaced to the user via the Omnigent server's session events
            API. When ``None``, inline elicitations are declined.
        :raises ValueError: If ``OMNIGENT_FEATURES`` is malformed, so the
            runner fails at startup rather than spawning unisolated.
        """
        self._specs: dict[str, _SpecEntry] = {}
        self._servers: dict[str, _SharedServerEntry] = {}
        self._lru: list[str] = []  # most-recent at end
        self._lock = asyncio.Lock()
        # Hold strong refs to fire-and-forget eviction-close tasks so
        # the GC doesn't cancel them mid-flight (RUF006).
        self._evict_tasks: set[asyncio.Task[None]] = set()
        self._stdio_cwd = stdio_cwd
        self._isolated_cwd: Path | None = None
        self._server_client = server_client
        host_tool_isolation_enabled()

    def _spec_stdio_cwd(self, spec: AgentSpec) -> tuple[Path | None, bool]:
        """Working directory for *spec*'s stdio servers, and whether it is the private one.

        Stdio servers run outside the agent sandbox. For a sandboxed agent the workspace is
        agent-writable, and launchers such as uv, npx or ``python -m`` load code and config from
        their working directory, so they start in a runner-private directory instead.
        """
        if not host_tools_isolated_for_spec(spec):
            return self._stdio_cwd, False
        if self._isolated_cwd is None:
            self._isolated_cwd = Path(tempfile.mkdtemp(prefix="omnigent-stdio-mcp-"))
        return self._isolated_cwd, True

    def _build_elicitation_callback(
        self,
    ) -> Callable[[str, ElicitRequestParams], Awaitable[ElicitResult | ErrorData]]:
        """
        Build an inline elicitation callback for MCP connections.

        When ``server_client`` is available, surfaces the
        elicitation to the user via the Omnigent server's session events
        API (approval card in web UI, y/a/n prompt in REPL) and
        parks until the user responds. Falls back to decline
        when no Omnigent server is available.

        :returns: Async callback ``(session_id, params) →
            ElicitResult``.
        """
        server_client = self._server_client

        async def _elicit(
            session_id: str,
            params: ElicitRequestParams,
        ) -> ElicitResult | ErrorData:
            """
            Handle an inline ``elicitation/create`` from the MCP
            server.

            When an Omnigent server client is available, POSTs a
            ``mcp_elicitation`` event to surface the approval
            prompt and parks on ``pending_approvals``. Otherwise
            declines.

            :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
            :param params: MCP elicitation params from the gateway.
            :returns: User verdict as an :class:`ElicitResult`, or ``ErrorData``
                when the question couldn't reach the user, so nobody was asked.
            """
            if server_client is None:
                _logger.warning(
                    "MCP elicitation callback: no Omnigent server client available — declining",
                    extra={"session_id": session_id},
                )
                return ElicitResult(action="decline")

            from omnigent.runner import pending_approvals

            message = getattr(params, "message", "")
            requested_schema = getattr(params, "requestedSchema", None)
            event_data: _JsonObject = {"message": message}
            body: _JsonObject = {
                "type": "mcp_elicitation",
                "data": event_data,
            }
            if requested_schema is not None:
                event_data["requestedSchema"] = requested_schema

            client = server_client
            while True:
                try:
                    # A rate limiter refuses before the server takes the question,
                    # so it is safe to wait the limit out and send it again.
                    resp = await wait_out_rate_limits(
                        lambda: client.post(
                            f"/v1/sessions/{session_id}/events", json=body, timeout=30.0
                        )
                    )
                    if resp.status_code == 429:
                        _logger.warning(
                            "MCP elicitation callback: still rate limited after waiting — "
                            "the question did not reach the user",
                            extra={"session_id": session_id},
                        )
                        return _unreachable("rate limited")
                    resp.raise_for_status()
                    data: object = resp.json()
                except Exception as exc:  # noqa: BLE001
                    _logger.warning(
                        "MCP elicitation callback: Omnigent server POST failed (%s) — "
                        "the question did not reach the user",
                        exc,
                        extra={"session_id": session_id},
                    )
                    return _unreachable(f"the server failed the request ({type(exc).__name__})")

                elicitation_id = data.get("elicitation_id") if isinstance(data, dict) else None
                if not isinstance(elicitation_id, str) or not elicitation_id:
                    _logger.warning(
                        "MCP elicitation callback: Omnigent server returned no "
                        "elicitation_id — the question did not reach the user",
                        extra={"session_id": session_id},
                    )
                    return _unreachable("the server's answer had no elicitation_id")

                # The runner-owned MCP execution is suspended in this callback.
                # A reconnect re-publishes the same question under a fresh id;
                # it never invokes the external tool again.
                try:
                    verdict = await pending_approvals.wait_for_user_verdict(
                        elicitation_id=elicitation_id,
                        conversation_id=session_id,
                        publish_event=lambda _s, _e: None,
                        retry_on_server_reconnect=True,
                    )
                except pending_approvals.ServerReconnected:
                    continue
                break

            if not verdict.approved:
                return ElicitResult(action="decline")

            # The person's own answer wins. The schema auto-fill is the
            # fallback for a surface that collected no fields — a bare
            # approve/reject card, or the REPL — where a consent-shaped
            # schema (a boolean, a lone enum, an explicit default) has only
            # one sensible value anyway.
            content = _validated_content(verdict.content, params)
            if content is None and verdict.content:
                # An answer WAS given but does not fit the schema. Guessing a
                # different one would repeat the very bug this path fixes —
                # the server acting on a value nobody chose — so fail closed.
                _logger.warning(
                    "MCP elicitation %s answer does not conform to the "
                    "requestedSchema — declining instead of substituting one",
                    elicitation_id,
                )
                return ElicitResult(action="decline")
            if content is None:
                content = _build_accept_content(params)
            if content is None and _schema_requires_fields(params):
                # The server requires fields nobody supplied, and the schema
                # gives nothing to fall back on. An accept without the fields
                # it requires is a malformed answer; declining is the outcome
                # the server already knows how to handle.
                _logger.info(
                    "MCP elicitation %s accepted with no content for a schema "
                    "that requires fields — declining instead",
                    elicitation_id,
                )
                return ElicitResult(action="decline")
            return ElicitResult(action="accept", content=content)

        return _elicit

    async def prewarm(self, spec: AgentSpec) -> None:
        """Register *spec*'s MCPs without spawning transports.

        This keeps runner startup cheap when a spec lists many MCPs; the
        first schema lookup or tool call still pays the server cold-start.
        """
        configs = [c for c in (spec.mcp_servers or []) if c.transport != "registry"]
        if not configs:
            return
        spec_cwd, isolated = self._spec_stdio_cwd(spec)
        spec_hash = compute_spec_hash(configs, spec_cwd)
        async with self._lock:
            self._ensure_entry(spec_hash, configs, spec_cwd, isolated=isolated)
            self._touch(spec_hash)

    async def schemas_for(self, spec: AgentSpec) -> McpSchemasResult:
        """Resolve MCP schemas for *spec*; awaits any in-flight connect."""
        configs = [c for c in (spec.mcp_servers or []) if c.transport != "registry"]
        if not configs:
            return McpSchemasResult(schemas=[], tool_names=set(), failures={})
        spec_cwd, isolated = self._spec_stdio_cwd(spec)
        spec_hash = compute_spec_hash(configs, spec_cwd)
        async with self._lock:
            entry = self._ensure_entry(spec_hash, configs, spec_cwd, isolated=isolated)
            self._touch(spec_hash)
            refs = list(entry.servers.values())
            for ref in refs:
                self._retain_server_ref(ref.entry)
            connect_tasks = {
                ref.server_hash: task
                for ref in refs
                if (task := self._ensure_connect_task(ref.entry, entry.spec_hash)) is not None
            }

        try:
            if connect_tasks:
                try:
                    await asyncio.gather(*connect_tasks.values())
                except Exception:
                    _logger.exception(
                        "runner mcp connect task raised; surfacing partial results",
                        extra={"session_id": runner_primary_session_id()},
                    )

            schemas: list[_JsonObject] = []
            tool_names: set[str] = set()
            failures: dict[str, str] = {}
            for ref in refs:
                server = ref.entry
                if server.error is not None:
                    failures[ref.config.name] = server.error
                    continue
                allowed = self._allowed_tools(ref)
                for td in server.tools:
                    schema = _mcp_tool_schema(ref.config.name, td, allowed)
                    if schema is None:
                        continue
                    schemas.append(schema)
                    schema_name = schema["name"]
                    if isinstance(schema_name, str):
                        tool_names.add(schema_name)
            return McpSchemasResult(schemas=schemas, tool_names=tool_names, failures=failures)
        finally:
            async with self._lock:
                for ref in refs:
                    self._release_server_ref(ref.entry, entry.spec_hash)

    async def call_tool(
        self,
        spec: AgentSpec,
        tool_name: str,
        arguments: _JsonObject,
        session_id: str | None = None,
    ) -> str:
        """
        Dispatch *tool_name* against the pool's cached MCP session.

        :param spec: Agent spec whose MCP servers to dispatch against.
        :param tool_name: Namespaced tool name, e.g.
            ``"github__list_issues"``.
        :param arguments: Decoded tool argument dict.
        :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
            Forwarded to the connection for inline elicitation
            context. ``None`` when no session is available.
        :returns: Tool result string.
        :raises McpElicitationRequired: When the MCP server returns
            an ``InputRequiredResult`` requiring user input before
            the tool can execute.
        """
        configs = [c for c in (spec.mcp_servers or []) if c.transport != "registry"]
        if not configs:
            raise RuntimeError(
                f"runner has no MCPs registered for this spec; cannot dispatch {tool_name!r}"
            )
        spec_cwd, isolated = self._spec_stdio_cwd(spec)
        spec_hash = compute_spec_hash(configs, spec_cwd)
        server_to_release: _SharedServerEntry | None = None
        try:
            if "__" in tool_name:
                async with self._lock:
                    entry = self._ensure_entry(spec_hash, configs, spec_cwd, isolated=isolated)
                    self._touch(spec_hash)
                    route_ref = self._resolve_tool_ref(entry, tool_name)
                    if route_ref is None:
                        raise RuntimeError(f"runner has no live MCP serving tool {tool_name!r}")
                    ref, bare_name = route_ref
                    self._retain_server_ref(ref.entry)
                    server_to_release = ref.entry
                    connect_task = self._ensure_connect_task(ref.entry, entry.spec_hash)

                if connect_task is not None:
                    await connect_task
                if (
                    ref.entry.error is None
                    and ref.entry.connection is not None
                    and self._server_has_allowed_tool(ref, bare_name)
                ):
                    route = (ref.entry, bare_name)
                else:
                    route = None
            else:
                await self.schemas_for(spec)
                async with self._lock:
                    existing_entry = self._specs.get(spec_hash)
                    route = (
                        None
                        if existing_entry is None
                        else self._resolve_tool_route_from_entry(existing_entry, tool_name)
                    )
                    if route is not None:
                        self._retain_server_ref(route[0])
                        server_to_release = route[0]

            if route is None:
                raise RuntimeError(f"runner has no live MCP serving tool {tool_name!r}")
            owning_server, bare_name = route
            if owning_server.connection is None:
                raise RuntimeError(f"runner has no live MCP serving tool {tool_name!r}")

            return await owning_server.connection.call_tool(
                bare_name,
                arguments,
                session_id=session_id,
            )
        finally:
            if server_to_release is not None:
                async with self._lock:
                    self._release_server_ref(server_to_release, spec_hash)

    def _resolve_tool_route(
        self,
        spec: AgentSpec,
        tool_name: str,
    ) -> tuple[_SharedServerEntry, str] | None:
        """
        Find the live server and bare MCP tool name for *tool_name*.

        Namespaced names must match their server prefix exactly. Bare names
        are accepted only for internal/test callers.
        """
        configs = [c for c in (spec.mcp_servers or []) if c.transport != "registry"]
        if not configs:
            return None
        spec_cwd, _isolated = self._spec_stdio_cwd(spec)
        spec_hash = compute_spec_hash(configs, spec_cwd)
        entry = self._specs.get(spec_hash)
        if entry is None:
            return None
        return self._resolve_tool_route_from_entry(entry, tool_name)

    def _resolve_tool_route_from_entry(
        self,
        entry: _SpecEntry,
        tool_name: str,
    ) -> tuple[_SharedServerEntry, str] | None:
        """Find a connected, allowed MCP tool route inside *entry*."""
        if "__" in tool_name:
            route_ref = self._resolve_tool_ref(entry, tool_name)
            if route_ref is None:
                return None
            ref, bare_tool = route_ref
            if ref.entry.error is not None:
                return None
            if self._server_has_allowed_tool(ref, bare_tool):
                return ref.entry, bare_tool
            return None

        for ref in self._ordered_server_refs(entry):
            server = ref.entry
            if server.error is not None:
                continue
            if self._server_has_allowed_tool(ref, tool_name):
                return server, tool_name
        return None

    @staticmethod
    def _ordered_server_refs(entry: _SpecEntry) -> list[_SpecServerRef]:
        """Prefer the longest namespace when server names overlap."""
        return sorted(entry.servers.values(), key=lambda ref: len(ref.config.name), reverse=True)

    def _resolve_tool_ref(
        self,
        entry: _SpecEntry,
        tool_name: str,
    ) -> tuple[_SpecServerRef, str] | None:
        """Find the spec ref addressed by a namespaced tool name."""
        if "__" not in tool_name:
            return None
        for ref in self._ordered_server_refs(entry):
            prefix = f"{ref.config.name}__"
            if not tool_name.startswith(prefix):
                continue
            bare_name = tool_name[len(prefix) :]
            if not self._is_tool_allowed(ref, bare_name) or not is_valid_tool_name(bare_name):
                return None
            return ref, bare_name
        return None

    @staticmethod
    def _allowed_tools(ref: _SpecServerRef) -> set[str] | None:
        tools = getattr(ref.config, "tools", None)
        return set(tools) if tools else None

    def _is_tool_allowed(self, ref: _SpecServerRef, bare_name: str) -> bool:
        allowed = self._allowed_tools(ref)
        return allowed is None or bare_name in allowed

    def _server_has_allowed_tool(self, ref: _SpecServerRef, bare_name: str) -> bool:
        return (
            self._is_tool_allowed(ref, bare_name)
            and is_valid_tool_name(bare_name)
            and any(td.name == bare_name for td in ref.entry.tools)
        )

    def _resolve_owning_server(
        self,
        spec: AgentSpec,
        tool_name: str,
    ) -> _SharedServerEntry | None:
        """
        Find the server entry that owns *tool_name*.

        Used by the MRTR retry path in ``/mcp/execute`` to access
        the ``McpServerConnection`` directly for
        ``call_tool_with_elicitation``.

        :param spec: Agent spec whose MCP servers to search.
        :param tool_name: Namespaced or bare MCP tool name.
        :returns: The owning shared server entry, or ``None`` if the
            tool is not found.
        """
        route = self._resolve_tool_route(spec, tool_name)
        return None if route is None else route[0]

    async def shutdown(self) -> None:
        """Best-effort close of every active MCP connection."""
        async with self._lock:
            servers = list(self._servers.values())
            connect_tasks = [
                task
                for server in servers
                if (task := server.connect_task) is not None and not task.done()
            ]
            for server in servers:
                server.ref_count = 0
            self._specs.clear()
            self._servers.clear()
            self._lru.clear()
            for task in connect_tasks:
                task.cancel()

        if connect_tasks:
            await asyncio.gather(*connect_tasks, return_exceptions=True)

        for server in servers:
            conn = server.connection
            if conn is None:
                continue
            server.connection = None
            server.tools = []
            try:
                await conn.close()
            except Exception:
                _logger.exception(
                    "error closing MCP %r (%s) during shutdown",
                    server.config.name,
                    server.server_hash,
                    extra={"session_id": runner_primary_session_id()},
                )

        if self._evict_tasks:
            await asyncio.gather(*list(self._evict_tasks), return_exceptions=True)

        if self._isolated_cwd is not None:
            shutil.rmtree(self._isolated_cwd, ignore_errors=True)
            self._isolated_cwd = None

    def _ensure_entry(
        self,
        spec_hash: str,
        configs: list[MCPServerConfig],
        spec_cwd: Path | None,
        *,
        isolated: bool,
    ) -> _SpecEntry:
        """Return or create the pool entry for *spec_hash*. Caller holds lock."""
        entry = self._specs.get(spec_hash)
        if entry is not None:
            return entry
        entry = _SpecEntry(spec_hash=spec_hash)
        for cfg in configs:
            declared = cfg.cwd if cfg.transport == "stdio" else None
            if declared and isolated:
                server_cwd = self._isolated_declared_cwd(cfg.name, declared, spec_cwd)
                declared = None if server_cwd == spec_cwd else declared
            elif declared:
                server_cwd = self._unisolated_declared_cwd(cfg.name, declared, spec_cwd)
            else:
                server_cwd = spec_cwd
            checks_declared = bool(declared) and isolated
            server_hash = compute_server_hash(cfg, server_cwd, isolated=checks_declared)
            server = self._servers.get(server_hash)
            if server is None:
                server = _SharedServerEntry(
                    server_hash=server_hash,
                    config=cfg,
                    cwd=server_cwd,
                    isolated=isolated and not declared,
                    checks_declared_cwd=checks_declared,
                )
                self._servers[server_hash] = server
            if server_hash not in entry.server_hashes:
                server.ref_count += 1
                entry.server_hashes.add(server_hash)
            entry.servers[cfg.name] = _SpecServerRef(
                config=cfg,
                server_hash=server_hash,
                entry=server,
            )
        self._specs[spec_hash] = entry
        self._lru.append(spec_hash)
        self._evict_if_needed()
        return entry

    def _touch(self, spec_hash: str) -> None:
        """Mark *spec_hash* most-recently used. Caller holds lock."""
        with contextlib.suppress(ValueError):
            self._lru.remove(spec_hash)
        self._lru.append(spec_hash)

    def _evict_if_needed(self) -> None:
        """LRU-evict over-capacity entries. Caller holds lock."""
        while len(self._lru) > _POOL_SPEC_CAPACITY:
            victim = self._lru.pop(0)
            entry = self._specs.pop(victim, None)
            if entry is None:
                continue
            _logger.info(
                "runner mcp pool evicting spec %s (over capacity %d)",
                victim,
                _POOL_SPEC_CAPACITY,
                extra={"session_id": runner_primary_session_id()},
            )
            self._release_spec_entry(victim, entry)

    def _release_spec_entry(self, spec_hash: str, entry: _SpecEntry) -> None:
        """Release one spec entry and close shared servers no longer referenced."""
        for server_hash in entry.server_hashes:
            server = self._servers.get(server_hash)
            if server is not None:
                self._release_server_ref(server, spec_hash)

    @staticmethod
    async def _safe_close(conn: McpServerConnection, owner: str, name: str) -> None:
        try:
            await conn.close()
        except Exception:
            _logger.exception(
                "error closing MCP %r for %s",
                name,
                owner,
                extra={"session_id": runner_primary_session_id()},
            )

    def _schedule_close(self, conn: McpServerConnection, owner: str, name: str) -> None:
        task = asyncio.create_task(
            self._safe_close(conn, owner, name),
            name=f"runner-mcp-close:{owner}:{name}",
        )
        self._evict_tasks.add(task)
        task.add_done_callback(self._evict_tasks.discard)

    @staticmethod
    def _retain_server_ref(server: _SharedServerEntry) -> None:
        server.ref_count += 1

    def _release_server_ref(self, server: _SharedServerEntry, owner: str) -> None:
        """Release one server ref. Caller holds ``self._lock``."""
        if server.ref_count <= 0:
            return
        server.ref_count -= 1
        if server.ref_count > 0:
            return
        if server.connect_task is not None and not server.connect_task.done():
            return

        self._servers.pop(server.server_hash, None)
        conn = server.connection
        server.connection = None
        server.tools = []
        if conn is not None:
            self._schedule_close(conn, owner, server.config.name)

    def _isolated_declared_cwd(
        self, name: str, declared: str, private: Path | None
    ) -> Path | None:
        """The declared cwd of an isolated agent's server, before the outside-workspace check.

        ``~`` is expanded. An absolute path that isn't a directory falls back to the runner-private
        directory, never the workspace; a relative one is kept so the check refuses it.
        """
        path = Path(declared).expanduser()
        if path.is_absolute() and not path.is_dir():
            _logger.warning(
                "runner mcp: declared cwd %r of server %r is not a directory; using the "
                "runner-private directory",
                declared,
                name,
                extra={"session_id": runner_primary_session_id()},
            )
            return private
        return path

    def _unisolated_declared_cwd(
        self, name: str, declared: str, default: Path | None
    ) -> Path | None:
        """The declared cwd of a server that isn't isolated, resolved the way a user expects.

        Nothing is enforced here: the agent isn't sandboxed, so its workspace is no less trusted
        than the server. A relative path is taken from the workspace and ``~`` is expanded.
        One that
        isn't a directory falls back to the default cwd, as if it weren't declared.
        """
        path = Path(declared).expanduser()
        if not path.is_absolute() and self._stdio_cwd is not None:
            path = self._stdio_cwd / path
        if path.is_dir():
            return path
        _logger.warning(
            "runner mcp: declared cwd %r of server %r is not a directory; using the default",
            declared,
            name,
            extra={"session_id": runner_primary_session_id()},
        )
        return default

    def _stdio_refusal(self, server: _SharedServerEntry) -> str | None:
        """Why *server* must not be spawned, or ``None``."""
        if server.config.transport != "stdio":
            return None
        if server.checks_declared_cwd:
            error = _declared_cwd_error(str(server.cwd or ""), self._stdio_cwd)
            return None if error is None else f"stdio MCP server {error}"
        if not server.isolated:
            return None
        refused = _workspace_relative_stdio_tokens(server.config, self._stdio_cwd)
        if not refused:
            return None
        return (
            f"stdio MCP server names workspace files {refused!r}, and isolate_host_tool_processes "
            "starts it outside the workspace; use absolute paths or declare the server's cwd "
            "outside the workspace (for an npx package installed in the workspace, pin a version, "
            "such as tsx@4, to run the registry copy)"
        )

    def _ensure_connect_task(
        self,
        server: _SharedServerEntry,
        spec_hash: str,
    ) -> asyncio.Task[None] | None:
        """Return an in-flight shared connect task, creating one if needed."""
        if server.connection is not None or server.refused:
            return None
        if server.connect_task is None or server.connect_task.done():
            server.connect_task = asyncio.create_task(
                self._connect_server(server, spec_hash),
                name=f"runner-mcp-connect:{server.server_hash}",
            )
        return server.connect_task

    async def _connect_server(self, server: _SharedServerEntry, spec_hash: str) -> None:
        """Connect one shared MCP server if needed."""
        close_after_connect: McpServerConnection | None = None
        current_task = asyncio.current_task()
        try:
            async with server.lock:
                if server.connection is not None:
                    return

                refusal = self._stdio_refusal(server)
                if refusal is not None:
                    # Refused here rather than spawned: from the private directory these fail
                    # with an opaque "Connection closed", and a workspace cwd is agent-writable.
                    async with self._lock:
                        server.error = f"ValueError: {refusal}"
                        server.refused = True
                        server.connection = None
                        server.tools = []
                    _logger.warning(
                        "runner mcp connect refused: spec=%s server_hash=%s server=%s error=%s",
                        spec_hash,
                        server.server_hash,
                        server.config.name,
                        server.error,
                        extra={"session_id": runner_primary_session_id()},
                    )
                    return
                conn = McpServerConnection(
                    config=server.config,
                    cwd=server.cwd,
                    elicitation_callback=self._build_elicitation_callback(),
                )
                try:
                    tools = await conn.connect()
                except asyncio.CancelledError:
                    record_connection_outcome(server.config.transport, "cancelled")
                    await self._safe_close(conn, spec_hash, server.config.name)
                    raise
                except Exception as exc:  # noqa: BLE001
                    record_connection_outcome(server.config.transport, "error")
                    async with self._lock:
                        server.error = _describe_connect_error(exc)
                        server.connection = None
                        server.tools = []
                    _logger.warning(
                        "runner mcp connect failed: spec=%s server_hash=%s server=%s error=%s",
                        spec_hash,
                        server.server_hash,
                        server.config.name,
                        server.error,
                        extra={"session_id": runner_primary_session_id()},
                    )
                    return

                record_connection_outcome(server.config.transport, "success")
                async with self._lock:
                    server.connection = conn
                    server.tools = tools
                    server.error = None
                    if server.ref_count <= 0:
                        self._servers.pop(server.server_hash, None)
                        server.connection = None
                        server.tools = []
                        close_after_connect = conn

                _logger.info(
                    "runner mcp connected: spec=%s server_hash=%s server=%s tools=%d",
                    spec_hash,
                    server.server_hash,
                    server.config.name,
                    len(tools),
                    extra={"session_id": runner_primary_session_id()},
                )
        finally:
            cleanup_conn: McpServerConnection | None = None
            async with self._lock:
                if server.connect_task is current_task:
                    server.connect_task = None
                if server.ref_count <= 0:
                    self._servers.pop(server.server_hash, None)
                    if server.connection is not None:
                        cleanup_conn = server.connection
                        server.connection = None
                        server.tools = []

            if cleanup_conn is not None and cleanup_conn is not close_after_connect:
                await self._safe_close(cleanup_conn, spec_hash, server.config.name)

        if close_after_connect is not None:
            await self._safe_close(close_after_connect, spec_hash, server.config.name)

    def server_statuses(self, spec: AgentSpec) -> list[_JsonObject]:
        """Connection state of each of *spec*'s pooled MCP servers that has tried to connect."""
        configs = [c for c in (spec.mcp_servers or []) if c.transport != "registry"]
        if not configs:
            return []
        entry = self._specs.get(compute_spec_hash(configs, self._stdio_cwd))
        if entry is None:
            return []
        statuses: list[_JsonObject] = []
        for name, ref in entry.servers.items():
            server = ref.entry
            if server.connection is not None:
                statuses.append({"name": name, "status": "connected"})
            elif server.connect_task is not None and not server.connect_task.done():
                statuses.append({"name": name, "status": "pending"})
            elif server.error is not None:
                statuses.append({"name": name, "status": "failed", "error": server.error})
        return statuses

    def status_snapshot(self) -> _JsonObject:
        """JSON-able view of pool state for introspection."""
        out_specs: list[_JsonObject] = []
        for spec_hash in self._lru:
            entry = self._specs.get(spec_hash)
            if entry is None:
                continue
            out_specs.append(
                {
                    "spec_hash": spec_hash,
                    "servers": [
                        {
                            "name": s.config.name,
                            "status": "ready"
                            if s.entry.connection is not None and s.entry.error is None
                            else ("failed" if s.entry.error else "pending"),
                            "tools": [t.name for t in s.entry.tools],
                            "error": s.entry.error,
                        }
                        for s in entry.servers.values()
                    ],
                }
            )
        return {"specs": out_specs}
