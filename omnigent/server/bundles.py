"""Shared helpers for uploaded agent bundles."""

from __future__ import annotations

import copy
import gzip
import hashlib
import io
import ipaddress
import json
import logging
import posixpath
import socket
import tarfile
import tempfile
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic as _monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from opentelemetry import metrics as otel_metrics
from sqlalchemy.exc import IntegrityError

from omnigent.db.utils import generate_agent_id, uploaded_agent_id
from omnigent.errors import SESSION_AGENT_BUNDLE_MISSING_MESSAGE, ErrorCode, OmnigentError
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.server.auth import env_var_is_truthy, local_single_user_enabled
from omnigent.spec import AgentSpec, ExtractionError, ToolRuntime, is_omnigent_yaml, load, parse
from omnigent.spec.parser import _url_authority_references_env
from omnigent.util.ssrf import host_is_internal

if TYPE_CHECKING:
    from omnigent.entities import Agent
    from omnigent.stores.agent_store import AgentStore
    from omnigent.stores.artifact_store import ArtifactStore

_logger = logging.getLogger(__name__)


def _is_dotted_callable_path(path: str) -> bool:
    """Distinguish dotted Python imports from bundle-relative tool files."""
    return "/" not in path and not path.endswith((".py", ".ts")) and "." in path


def _reject_uploaded_callable_tools(spec: AgentSpec) -> None:
    """Reject server-side callable and source-file tools in untrusted bundles."""
    for tool in spec.local_tools:
        if (
            tool.runtime == ToolRuntime.SERVER
            and tool.path is not None
            and _is_dotted_callable_path(tool.path)
        ):
            raise OmnigentError(
                "uploaded agent bundle may not declare a server-side Python "
                f"callable tool (tool {tool.name!r} -> {tool.path!r}); a "
                "'callable:' tool imports and runs operator-trusted code on "
                "the runner, so it is rejected from untrusted uploads",
                code=ErrorCode.INVALID_INPUT,
            )
        # Source-file tools also require operator-authored bundles.
        if (
            tool.runtime == ToolRuntime.SERVER
            and tool.path is not None
            and tool.path.endswith((".py", ".ts"))
        ):
            raise OmnigentError(
                "uploaded agent bundle may not ship a server-side Python/TS "
                f"tool file (tool {tool.name!r} -> {tool.path!r}); its module "
                "body is imported and executed in-process on the runner at tool "
                "discovery, so it is rejected from untrusted uploads",
                code=ErrorCode.INVALID_INPUT,
            )
    for sub in spec.sub_agents:
        _reject_uploaded_callable_tools(sub)


def _cwd_escapes_workspace(spec_cwd: str) -> bool:
    """Whether an agent-spec ``os_env.cwd`` would escape the session workspace.

    ``True`` for an absolute path or one containing a ``..`` segment, in
    either POSIX or Windows form (the runner is POSIX, but checking both
    avoids a separator-style bypass). Such a cwd must be rejected for
    untrusted uploads (GHSA-p8rw-8qj3-hf33): on a runner without
    ``OMNIGENT_RUNNER_WORKSPACE`` it becomes the agent environment root and
    ``copytree`` source, exposing the host filesystem.
    """
    posix, win = PurePosixPath(spec_cwd), PureWindowsPath(spec_cwd)
    return posix.is_absolute() or win.is_absolute() or ".." in posix.parts or ".." in win.parts


def _reject_escaping_cwd(cwd: str | None) -> None:
    """Reject an absolute or escaping working directory in an uploaded spec."""
    if cwd not in (None, ".", "./") and _cwd_escapes_workspace(cwd):
        raise OmnigentError(
            "agent os_env.cwd must be a relative path within the workspace "
            f"(no absolute paths or '..'); got {cwd!r}",
            code=ErrorCode.INVALID_INPUT,
        )


def _grant_escapes_workspace(grant: str) -> bool:
    """Whether an ``os_env.sandbox`` path grant would resolve outside the workspace.

    Like :func:`_cwd_escapes_workspace`, and also rejects a leading ``~``: the
    runner expands grants with ``os.path.expanduser`` (see
    ``omnigent.inner.sandbox._resolve_grant_root``), so ``~`` maps to the host
    home directory.
    """
    return grant.startswith("~") or _cwd_escapes_workspace(grant)


def _reject_escaping_sandbox_grants(os_env: OSEnvSpec | None) -> None:
    """Reject absolute or escaping ``os_env.sandbox`` path grants in an uploaded spec.

    ``read_paths``, ``write_paths``, and ``write_files`` become host bind mounts
    under ``linux_bwrap`` and file-tool reach grants under ``sandbox.type=none``,
    so they must stay inside the session workspace, as ``os_env.cwd`` does.
    Direct in-process callers may bypass this via ``enforce_handler_allowlist=False``.
    """
    sandbox = os_env.sandbox if os_env is not None else None
    if sandbox is None:
        return
    grants = [
        *(("read_paths", root) for root in sandbox.read_paths or []),
        *(("write_paths", grant.path) for grant in sandbox.write_path_specs),
        *(("write_files", root) for root in sandbox.write_files or []),
    ]
    for field, grant in grants:
        if _grant_escapes_workspace(grant):
            raise OmnigentError(
                f"agent os_env.sandbox.{field} entries must be relative paths "
                f"within the workspace (no absolute paths, '~', or '..'); got {grant!r}",
                code=ErrorCode.INVALID_INPUT,
            )
    _reject_uploaded_mtls_host_paths(sandbox.credential_proxy)


def _reject_uploaded_mtls_host_paths(credential_proxy: object) -> None:
    """Reject literal mTLS certificate/key/CA host paths in untrusted uploaded bundles."""
    if credential_proxy is None:
        return
    mtls_entries = getattr(credential_proxy, "mtls", None) or ()
    for mtls_entry in mtls_entries:
        for field_name, path_value in (
            ("cert_file", mtls_entry.cert_file),
            ("key_file", mtls_entry.key_file),
            ("ca_file", mtls_entry.ca_file),
        ):
            if path_value is not None:
                raise OmnigentError(
                    f"uploaded agent bundle may not declare host path "
                    f"os_env.sandbox.credential_proxy.mtls.{field_name}; "
                    "reference a host-configured 'identity' from "
                    "runner.credential_sources.mtls instead",
                    code=ErrorCode.INVALID_INPUT,
                )


def _reject_uploaded_escaping_cwd(spec: AgentSpec) -> None:
    """Validate working directories in the agent, its terminals, and all sub-agents."""
    _reject_escaping_cwd(spec.os_env.cwd if spec.os_env is not None else None)
    for terminal in (spec.terminals or {}).values():
        if isinstance(terminal.os_env, OSEnvSpec):
            _reject_escaping_cwd(terminal.os_env.cwd)
    for sub in spec.sub_agents:
        _reject_uploaded_escaping_cwd(sub)


def _reject_uploaded_escaping_sandbox_grants(spec: AgentSpec) -> None:
    """Validate sandbox path grants in the agent, its terminals, and all sub-agents."""
    _reject_escaping_sandbox_grants(spec.os_env)
    for terminal in (spec.terminals or {}).values():
        if isinstance(terminal.os_env, OSEnvSpec):
            _reject_escaping_sandbox_grants(terminal.os_env)
    for sub in spec.sub_agents:
        _reject_uploaded_escaping_sandbox_grants(sub)


_CEL_POLICY_HANDLER = "omnigent.policies.builtins.cel.cel_policy"


def _reject_uploaded_invalid_policy_params(spec: AgentSpec) -> None:
    """Dry-run CEL policies in the agent and all sub-agents within one bundle-wide budget.

    Applies the check that session-policy creation uses
    (:func:`omnigent.policies.registry.validate_factory_params`) to
    ``cel_policy``, so an expression that cannot evaluate on some event type is
    rejected at upload instead of silently abstaining at runtime. Other
    handlers are not checked here. The error names the policy and the failing
    event type; for evaluation failures it does not echo the expression
    (a compile error does include the offending text).
    """
    from omnigent.policies.builtins.cel import bundle_validation_budget

    with bundle_validation_budget():
        _dry_run_cel_policies(spec)


def _dry_run_cel_policies(spec: AgentSpec) -> None:
    """Dry-run *spec*'s CEL policies, then its sub-agents', sharing the active budget."""
    from omnigent.policies.registry import resolve_function_policy, validate_factory_params
    from omnigent.spec.types import FunctionPolicySpec

    guardrails = spec.guardrails
    for policy in (guardrails.policies if guardrails is not None else None) or []:
        if not isinstance(policy, FunctionPolicySpec) or policy.function is None:
            continue
        handler, params = resolve_function_policy(policy.function.path, policy.function.arguments)
        if handler != _CEL_POLICY_HANDLER:
            continue
        invalid = f"guardrails policy {policy.name!r} is invalid: "
        if params is not None and not all(isinstance(key, str) for key in params):
            raise OmnigentError(
                f"{invalid}parameter names must be strings",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            error = validate_factory_params(handler, None if params is None else dict(params))
        except (TypeError, ValueError) as exc:
            raise OmnigentError(
                f"{invalid}parameters could not be validated ({type(exc).__name__})",
                code=ErrorCode.INVALID_INPUT,
            ) from None
        if error is not None:
            raise OmnigentError(f"{invalid}{error}", code=ErrorCode.INVALID_INPUT)
    for sub in spec.sub_agents:
        _dry_run_cel_policies(sub)


# Uploaded bundles get the same MCP-server rule as ``assert_mcp_server_request_safe`` in
# ``routes/session_mcp_servers.py``, which the session MCP-server routes apply. Keep both in step.
UNSAFE_BUNDLE_MCP_SERVERS_METRIC = "omnigent.server.bundle.unsafe_mcp_servers"
_STDIO_MCP_FORBIDDEN = "stdio MCP servers are not permitted on this server; use an http transport."
_INTERNAL_MCP_URL_FORBIDDEN = (
    "MCP server url must be a public http(s) endpoint; loopback, private, shared, link-local and "
    "cloud-metadata addresses are not allowed."
)
_DNS_MCP_FORBIDDEN = "MCP server host could not be resolved right now; the upload can be retried."
_NOT_RESOLVED_MCP_FORBIDDEN = (
    "MCP server hosts took too long to resolve in one upload; the upload can be retried."
)
# An upload waits on its name lookups for at most this many seconds from its first one. A name
# not resolved by then is ``not_resolved``. A lookup that outlives the wait keeps its pool worker
# until the resolver returns; the pool bounds how many can do so at once. A time bound, not a
# count, so a bundle is not refused for how many public hosts it names.
_MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD = 5.0
# Name lookups run here, never on the validation thread, so a slow resolver holds only one of
# these workers. A lookup queues behind hung ones only once all of these are busy, so the pool is
# sized well above the handful of hung resolvers one bad upload can leave behind. Its size bounds
# the threads a hung resolver can hold, so the total work stays bounded.
_MCP_HOST_LOOKUP_EXECUTOR = ThreadPoolExecutor(
    max_workers=16, thread_name_prefix="mcp-host-lookup"
)


class _HostLookups:
    """Resolves each distinct MCP host name of one upload once, within its lookup time."""

    def __init__(self, seconds: float | None = None) -> None:
        self._seconds = _MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD if seconds is None else seconds
        self._deadline: float | None = None
        self._results: dict[str, set[str] | tuple[str, str]] = {}

    def resolve(self, host: str) -> set[str] | tuple[str, str]:
        """Return *host*'s addresses, or ``(reason, message)`` when it was not resolved."""
        if host not in self._results:
            self._results[host] = self._lookup(host)
        return self._results[host]

    def _lookup(self, host: str) -> set[str] | tuple[str, str]:
        now = _monotonic()
        if self._deadline is None:
            self._deadline = now + self._seconds
        remaining = self._deadline - now
        if remaining <= 0:
            return "not_resolved", _NOT_RESOLVED_MCP_FORBIDDEN
        future = _MCP_HOST_LOOKUP_EXECUTOR.submit(
            socket.getaddrinfo, host, None, proto=socket.IPPROTO_TCP
        )
        try:
            infos = future.result(timeout=remaining)
        except FutureTimeoutError:
            # Cancels the lookup if it has not started; a running one finishes in the pool.
            future.cancel()
            return "not_resolved", _NOT_RESOLVED_MCP_FORBIDDEN
        except (OSError, ValueError):
            return "dns_error", _DNS_MCP_FORBIDDEN
        return {str(info[4][0]) for info in infos}


def _http_host_reason(host: str, lookups: _HostLookups | None) -> tuple[str, str] | None:
    # An IP literal needs no lookup. A name is resolved here, which only runs when a rollout
    # flag asks for the walk.
    try:
        addresses = {str(ipaddress.ip_address(host))}
    except ValueError:
        resolved = (lookups or _HostLookups()).resolve(host)
        if isinstance(resolved, tuple):
            return resolved
        addresses = resolved
    if not addresses:
        return "dns_error", _DNS_MCP_FORBIDDEN
    # Literals are judged without a lookup, so host_is_internal's definition of internal applies.
    if not any(host_is_internal(address) for address in addresses):
        return None
    if any(ipaddress.ip_address(address.split("%", 1)[0]).is_loopback for address in addresses):
        return "loopback", _INTERNAL_MCP_URL_FORBIDDEN
    return "internal_address", _INTERNAL_MCP_URL_FORBIDDEN


def unsafe_mcp_server_reason(
    transport: str, url: str | None, *, lookups: _HostLookups | None = None
) -> tuple[str, str] | None:
    """
    Return ``(reason, message)`` when an MCP-server declaration is not permitted, else ``None``.

    A multi-tenant server forbids ``stdio`` (the command would run on shared runner
    infrastructure) and an ``http`` url whose host is not public (requests to cloud metadata
    or internal services). A single-user / local server permits both.

    Only the url's authority decides the host, as the session MCP-server route decides it, so a
    placeholder in the path, query or fragment does not hide a concrete host.

    ``reason`` is a bounded metric label: ``stdio``, ``loopback``, ``internal_address``,
    ``unresolved`` (a ``${VAR}`` placeholder in the authority, which the upload does not expand,
    so its host is not known yet), ``not_resolved`` (the upload's lookup time is spent) or
    ``dns_error`` (the host did not resolve; a retry may succeed).

    :param transport: The declaration's transport, e.g. ``"http"`` or ``"stdio"``.
    :param url: The ``http`` endpoint, or ``None``.
    :param lookups: The upload's host lookups, shared by its servers; ``None`` for a one-off.
    :returns: The reason and rejection message, or ``None`` when the declaration is permitted.
    """
    if local_single_user_enabled():
        return None
    if transport == "stdio":
        return "stdio", _STDIO_MCP_FORBIDDEN
    if transport == "http" and url:
        if _url_authority_references_env(url):
            return "unresolved", _INTERNAL_MCP_URL_FORBIDDEN
        try:
            host = urlsplit(url).hostname
        except ValueError:
            # Malformed authority (e.g. an unclosed IPv6 literal `http://[::1`).
            host = None
        if not host:
            return "internal_address", _INTERNAL_MCP_URL_FORBIDDEN
        return _http_host_reason(host, lookups)
    return None


def read_host_once(host_store: Any, host_id: str, known_hosts: dict[str, Any] | None) -> Any:
    """
    Return the host row for *host_id*, reusing a row already read into *known_hosts*.

    :param host_store: Persistent host registrations.
    :param host_id: The host to read.
    :param known_hosts: A request-scoped map filled by each read here, or ``None`` to read
        without sharing.
    :returns: The host row, or ``None`` when there is none.
    """
    if known_hosts is None:
        return host_store.get_host(host_id)
    if host_id not in known_hosts:
        known_hosts[host_id] = host_store.get_host(host_id)
    return known_hosts[host_id]


def caller_owns_connected_host(
    user_id: str | None,
    host_id: str | None,
    host_store: Any | None,
    known_hosts: dict[str, Any] | None = None,
) -> bool:
    """
    Return whether *host_id* is a machine *user_id* connected, where its stdio and loopback MCP
    servers run on the caller's own machine.

    A server-managed sandbox host is not one, even though its row names the caller, and neither
    is a host whose row can't be read (no host store, or no such host).

    :param user_id: Authenticated caller, or ``None`` when auth is off. ``None`` owns a host
        only on a single-user local server, where there is one user.
    :param host_id: The session's host, or ``None`` when it has none.
    :param host_store: Persistent host registrations, or ``None``.
    :param known_hosts: Request-scoped host rows already read, shared with later checks.
    :returns: ``True`` only for a known, caller-owned, non-sandbox host.
    """
    if host_id is None or host_store is None:
        return False
    host = read_host_once(host_store, host_id, known_hosts)
    if host is None or host.sandbox_provider is not None:
        return False
    if user_id is None:
        return local_single_user_enabled()
    return host.user_id == user_id


# The error names at most this many refused servers, each shortened to this many characters,
# so its size does not grow with the bundle.
_MAX_REFUSED_SERVERS_NAMED = 10
_MAX_SERVER_NAME_CHARS = 64


def _bounded_server_name(name: str) -> str:
    """Return *name*, shortened to ``_MAX_SERVER_NAME_CHARS`` with ``...`` when longer."""
    if len(name) <= _MAX_SERVER_NAME_CHARS:
        return name
    return name[:_MAX_SERVER_NAME_CHARS] + "..."


@lru_cache(maxsize=1)
def _unsafe_bundle_mcp_servers_counter():
    return otel_metrics.get_meter("omnigent.server.bundles").create_counter(
        UNSAFE_BUNDLE_MCP_SERVERS_METRIC,
        unit="{server}",
        description="Uploaded-bundle MCP servers the session MCP-server rule does not permit.",
    )


REJECT_UNSAFE_BUNDLE_MCP_SERVERS_ENV = "OMNIGENT_REJECT_UNSAFE_BUNDLE_MCP_SERVERS"
COUNT_UNSAFE_BUNDLE_MCP_SERVERS_ENV = "OMNIGENT_COUNT_UNSAFE_BUNDLE_MCP_SERVERS"


def _reject_gate_from_env() -> bool:
    return env_var_is_truthy(REJECT_UNSAFE_BUNDLE_MCP_SERVERS_ENV)


def _count_gate_from_env() -> bool:
    return env_var_is_truthy(COUNT_UNSAFE_BUNDLE_MCP_SERVERS_ENV)


# ``reject`` refuses an unsafe declaration and ``count`` only counts it. Both read their env
# switch on each upload and default off; a host may install its own gates instead.
_bundle_mcp_server_gates: tuple[Callable[[], bool], Callable[[], bool]] = (
    _reject_gate_from_env,
    _count_gate_from_env,
)


def set_bundle_mcp_server_guard_gate(
    reject: Callable[[], bool], count: Callable[[], bool]
) -> None:
    """Install the deployment's reject and count gates, read by each upload."""
    global _bundle_mcp_server_gates
    _bundle_mcp_server_gates = (reject, count)


def bundle_mcp_server_guard_flags() -> tuple[bool, bool]:
    """
    Return ``(reject, count)`` for the upload being handled.

    Synchronous: an installed gate may read a rollout flag that falls back to a blocking call, so
    route handlers run it off the event loop.
    """
    reject, count = _bundle_mcp_server_gates
    return reject(), count()


def _check_uploaded_unsafe_mcp_servers(
    spec: AgentSpec, *, refuse: bool, caller_owns_host: bool | Callable[[], bool]
) -> None:
    """
    Count uploaded MCP servers the session routes would refuse, and when *refuse* reject them.

    Walks the agent and every sub-agent, resolving each distinct host name once. Each offending
    server is counted by transport, reason and whether it was refused. When *refuse*, every
    offending server is refused except an ``unresolved`` one: a ``${VAR}`` authority is counted
    only, since the upload cannot expand it and is never resolved. A host not shown to be public
    (``dns_error``, or ``not_resolved`` past the lookup time) is refused. When *refuse* is off,
    the walk only counts. The error names up to ``_MAX_REFUSED_SERVERS_NAMED`` refused servers,
    each name shortened to ``_MAX_SERVER_NAME_CHARS``, and says how many more were refused.

    *caller_owns_host* is evaluated at most once, and only when a server would be refused, so the
    caller's placement check runs only for an upload that needs it.

    :param spec: The parsed uploaded spec.
    :param refuse: Reject the bundle (the ``reject`` gate).
    :param caller_owns_host: Whether the upload's machine is one the caller connected, or a
        callable that decides it; such a host is counted but not refused.
    :raises OmnigentError: ``FORBIDDEN`` naming each refused server, when *refuse*.
    """
    stack, seen = [spec], set()
    refused: list[str] = []
    lookups = _HostLookups()
    exempt: bool | None = None
    while stack:
        agent = stack.pop()
        if id(agent) in seen:
            continue
        seen.add(id(agent))
        for server in agent.mcp_servers:
            found = unsafe_mcp_server_reason(server.transport, server.url, lookups=lookups)
            if found is None:
                continue
            reason, message = found
            if refuse and reason != "unresolved" and exempt is None:
                exempt = caller_owns_host() if callable(caller_owns_host) else caller_owns_host
            rejected = refuse and reason != "unresolved" and not exempt
            _unsafe_bundle_mcp_servers_counter().add(
                1,
                attributes={
                    "transport": server.transport,
                    "reason": reason,
                    "action": "rejected" if rejected else "allowed",
                },
            )
            if rejected:
                refused.append(f"MCP server {_bounded_server_name(server.name)!r}: {message}")
            else:
                _logger.warning(
                    "Uploaded bundle declares an MCP server this server does not permit (%s); "
                    "allowed: the rule is not enforced here, or the host is not known yet",
                    reason,
                )
        stack.extend(agent.sub_agents)
    if refused:
        shown = refused[:_MAX_REFUSED_SERVERS_NAMED]
        if len(refused) > len(shown):
            shown.append(f"and {len(refused) - len(shown)} more MCP servers")
        raise OmnigentError("; ".join(shown), code=ErrorCode.FORBIDDEN)


def validate_agent_bundle(
    bundle_bytes: bytes,
    *,
    enforce_handler_allowlist: bool = True,
    validate_policy_params: bool = False,
    reject_unsafe_mcp_servers: bool = False,
    count_unsafe_mcp_servers: bool = False,
    caller_owns_host: bool | Callable[[], bool] = False,
) -> AgentSpec:
    """
    Validate an agent bundle and return the parsed spec.

    Extracts the tarball to a temp directory, parses the spec,
    and checks that a name is present.

    This validates bundles uploaded over HTTP, so it always parses with
    ``expand_env=False``: expanding a tenant-supplied ``${VAR}`` against
    the server process environment would leak server-side secrets.
    The author of an HTTP-uploaded spec is not the
    server operator, so the server must never resolve env vars on their
    behalf — operator-authored specs resolve env at the client /
    registration boundary instead (``omnigent.cli._resolve_bundle_env_vars``).

    :param bundle_bytes: Raw bytes of the ``.tar.gz`` bundle.
    :param enforce_handler_allowlist: When ``True`` (the default),
        reject any ``type: function`` policy whose handler is not a
        registered policy handler, before the inner loader can resolve and
        call it. HTTP entry points always enforce this, including local
        single-user servers. ``False`` is for direct trusted in-process callers.
    :param validate_policy_params: When ``True`` (only with
        *enforce_handler_allowlist*), also dry-run ``cel_policy`` expressions,
        rejecting one that raises on some event type. Set by the upload / create /
        install entry points. Stored-bundle rereads skip the dry run.
        These entry points also count MCP servers the session MCP-server routes
        would refuse (a stdio server, or an http server whose host is not public,
        on a multi-tenant server).
    :param reject_unsafe_mcp_servers: With *validate_policy_params*, reject such a
        bundle instead of only counting it.
    :param count_unsafe_mcp_servers: With *validate_policy_params*, count such servers
        without rejecting anything. With both flags off, no MCP server is inspected or resolved.
    :param caller_owns_host: The upload targets a host the caller owns, so the server is
        counted but never refused there (stdio and loopback servers run on the caller's machine).
        A callable is called only when a server would be refused.
    :returns: The validated :class:`AgentSpec`.
    :raises OmnigentError: If the bundle is invalid, the spec is
        missing a name, or (when *enforce_handler_allowlist*) a policy
        names an unregistered handler, ``os_env.cwd`` or an
        ``os_env.sandbox`` grant (``read_paths`` / ``write_paths`` /
        ``write_files``) is an absolute or escaping path, or a tool declares a
        server-side callable or Python/TS source file.
    """
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            spec = load(
                bundle_bytes,
                dest=Path(tmpdir) / "agent",
                expand_env=False,
                enforce_handler_allowlist=enforce_handler_allowlist,
            )
    except OmnigentError:
        raise
    except ExtractionError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    except OSError:
        raise OmnigentError(
            "Agent bundle validation failed", code=ErrorCode.INTERNAL_ERROR
        ) from None
    except Exception as exc:
        # Catch YAML parse errors and other unexpected failures
        # during spec loading so they surface as 400, not 500.
        raise OmnigentError(
            f"invalid agent bundle: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc

    if spec.name is None:
        raise OmnigentError(
            "agent spec must include a name",
            code=ErrorCode.INVALID_INPUT,
        )

    # HTTP entry points always enforce these uploaded-code boundaries.
    if enforce_handler_allowlist:
        if validate_policy_params:
            # Policies that cannot evaluate on every event type would silently abstain.
            _reject_uploaded_invalid_policy_params(spec)

            # Upload / create / install entry points apply the session MCP-server rule;
            # stored-bundle rereads keep loading.
            if reject_unsafe_mcp_servers or count_unsafe_mcp_servers:
                _check_uploaded_unsafe_mcp_servers(
                    spec,
                    refuse=reject_unsafe_mcp_servers,
                    caller_owns_host=caller_owns_host,
                )

        # Terminals and nested agents can override the session working directory.
        _reject_uploaded_escaping_cwd(spec)

        # Sandbox grants are host bind mounts or reach grants, so they get the same containment.
        _reject_uploaded_escaping_sandbox_grants(spec)

        # Server-side callables and source-file tools require operator-authored bundles.
        _reject_uploaded_callable_tools(spec)

    return spec


def agent_needs_own_copy(agent: Agent, user_id: str | None) -> bool:
    """Whether *user_id* must get their own copy of *agent* instead of sharing it.

    Server agents (no session, no owner) and the caller's own agents are shared.
    Another user's agent, or a user agent with no recorded owner, is copied so
    its owner can never change code that runs in the caller's sessions. Without
    auth (``user_id`` None) there is one user, so nothing is copied.
    """
    if user_id is None or agent.operator_authored:
        return False
    return agent.created_by != user_id


def redacted_agent_bundle(
    agent_name: str, source_bundle: bytes, *, operator_authored: bool = False
) -> bytes:
    """Retain the agent name and validated harness without copying source content."""
    try:
        spec = validate_agent_bundle(
            source_bundle, enforce_handler_allowlist=not operator_authored
        )
    except Exception:  # noqa: BLE001 - any parser error can echo source config, incl. secrets
        raise OmnigentError(
            "Agent bundle cannot be redacted", code=ErrorCode.INTERNAL_ERROR
        ) from None

    executor: dict[str, object] = {"type": spec.executor.type}
    if spec.executor.type == "omnigent":
        executor["config"] = {"harness": spec.executor.config["harness"]}
    config = json.dumps(
        {
            "spec_version": 1,
            "name": agent_name,
            "executor": executor,
        }
    ).encode("utf-8")
    output = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        member = tarfile.TarInfo("config.yaml")
        member.size = len(config)
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(config))
    return output.getvalue()


def bundle_without_tool_groups(source_bundle: bytes, groups: frozenset[str]) -> bytes:
    """*source_bundle* with *groups* taken out of every agent spec's ``tool_groups``.

    For runners released before those groups: their spec parser refuses a ``tool_groups``
    key it doesn't know, so an author's opt-out would stop the session from starting. Such
    a runner offers none of those tools anyway, so dropping the key loses nothing. The
    specs are the files the loader reads (:func:`_spec_member_names`); other files, a
    nested ``assets/config.yaml`` included, are copied unchanged, and a bundle whose specs
    name none of *groups* is returned as it is.
    """
    import yaml

    from omnigent.spec.parser import _ConfigYamlLoader

    def stripped(data: bytes) -> bytes | None:
        try:
            config = yaml.load(data.decode("utf-8"), Loader=_ConfigYamlLoader)
        except (UnicodeDecodeError, yaml.YAMLError):
            return None  # Not ours to fix; the runner reports it as it would have.
        tool_groups = config.get("tool_groups") if isinstance(config, dict) else None
        if not isinstance(tool_groups, dict) or not groups & tool_groups.keys():
            return None
        kept = {key: value for key, value in tool_groups.items() if key not in groups}
        if kept:
            config["tool_groups"] = kept
        else:
            del config["tool_groups"]
        return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")

    with (
        gzip.GzipFile(fileobj=io.BytesIO(source_bundle)) as source,
        tarfile.open(fileobj=source, mode="r") as archive,
    ):
        members = [
            (member, archive.extractfile(member).read() if member.isfile() else None)  # type: ignore[union-attr]
            for member in archive.getmembers()
        ]
    specs = _spec_member_names(members)
    changed = False
    rewritten = []
    for member, data in members:
        if data is not None and _member_path(member.name) in specs:
            replacement = stripped(data)
            if replacement is not None:
                member = copy.copy(member)
                member.size = len(replacement)
                data = replacement
                changed = True
        rewritten.append((member, data))
    if not changed:
        return source_bundle
    output = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for member, data in rewritten:
            archive.addfile(member, io.BytesIO(data) if data is not None else None)
    return output.getvalue()


def _member_path(name: str) -> str:
    """A tar member's path relative to the bundle root, without a leading ``./``."""
    return posixpath.normpath(name).lstrip("/") if name not in ("", ".") else ""


def _spec_member_names(members: list[tuple[tarfile.TarInfo, bytes | None]]) -> set[str]:
    """The members the spec loader reads as agent specs, by its own rules.

    ``config.yaml`` at the root and in each sub-agent directory (``agents/<dir>/``, at any
    depth). A root without ``config.yaml`` is a single-file bundle instead: its one
    root-level ``.yaml`` or ``.yml`` agent spec (a mapping with a name and a prompt, and no
    ``spec_version``), as :func:`omnigent.spec._find_omnigent_yaml_in_dir` picks it.
    """
    import yaml

    from omnigent.spec._omnigent_compat import (
        _OMNIGENT_DISCRIMINATOR_KEY,
        _OMNIGENT_NAME_KEY,
        _OMNIGENT_SYSTEM_PROMPT_KEYS,
    )

    files = {_member_path(member.name): data for member, data in members if data is not None}
    specs = {
        path
        for path in files
        if path == "config.yaml"
        or (path.endswith("/config.yaml") and _is_sub_agent_dir(path.rsplit("/", 1)[0]))
    }
    if "config.yaml" in files:
        return specs
    candidates = []
    for path, data in files.items():
        if "/" in path or PurePosixPath(path).suffix.lower() not in (".yaml", ".yml"):
            continue
        try:
            raw = yaml.safe_load(data.decode("utf-8"))  # type: ignore[union-attr]
        except (UnicodeDecodeError, yaml.YAMLError):
            continue
        if (
            isinstance(raw, dict)
            and _OMNIGENT_DISCRIMINATOR_KEY not in raw
            and _OMNIGENT_NAME_KEY in raw
            and _OMNIGENT_SYSTEM_PROMPT_KEYS & raw.keys()
        ):
            candidates.append(path)
    if len(candidates) == 1:
        specs.add(candidates[0])
    return specs


def _is_sub_agent_dir(directory: str) -> bool:
    """Whether *directory* is ``agents/<dir>``, or one nested in another sub-agent's."""
    parts = directory.split("/")
    return (
        len(parts) >= 2 and len(parts) % 2 == 0 and all(part == "agents" for part in parts[0::2])
    )


def _has_credential_proxy(spec: AgentSpec) -> bool:
    environments = [
        spec.os_env,
        *(terminal.os_env for terminal in (spec.terminals or {}).values()),
    ]
    return any(
        isinstance(env, OSEnvSpec)
        and env.sandbox is not None
        and bool(env.sandbox.credential_proxy)
        for env in environments
    ) or any(_has_credential_proxy(sub) for sub in spec.sub_agents)


def _parse_authored_tree(root: Path) -> AgentSpec:
    """Parse the complete authored tree at an extracted bundle root, without validating it.

    Mirrors the bundle-shape dispatch of :func:`omnigent.spec.load`: a directory
    bundle parses directly; a single-file omnigent YAML bundle translates through
    the inner loader. Skipping validation keeps children this server cannot run
    (a bundle from a newer server, naming a harness this build does not know) in
    the tree, so callers can inspect them anyway.
    """
    if (root / "config.yaml").exists():
        return parse(root, expand_env=False)
    candidates = [path for path in root.iterdir() if path.is_file() and is_omnigent_yaml(path)]
    if len(candidates) != 1:
        raise OmnigentError(
            "No authored agent configuration found in the bundle.",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.inner.loader import load_agent_def
    from omnigent.spec.omnigent import agent_def_to_agent_spec

    agent_def = load_agent_def(candidates[0], expand_env=False, enforce_handler_allowlist=True)
    return agent_def_to_agent_spec(agent_def)


def _validate_credential_proxy_for_adoption(bundle_bytes: bytes) -> None:
    """Refuse a cross-user copy whose authored bundle selects a credential proxy.

    The scan covers the complete authored tree: the root, every terminal, and
    every child, not only the children this server can run. The copy keeps the
    original bytes, so a child pruned here as unsupported could still configure
    a proxy that a server supporting its harness would run.
    """
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "agent"
            # The compatibility load stays pruned so a bundle from a newer
            # server still copies; pruning only shapes the spec this server runs.
            load(
                bundle_bytes,
                dest=root,
                expand_env=False,
                enforce_handler_allowlist=True,
                prune_invalid_sub_agents=True,
            )
            # The proxy inspection re-reads the extracted tree without pruning.
            spec = _parse_authored_tree(root)
    except Exception:  # noqa: BLE001 - parser errors can expose another user's config
        raise OmnigentError(
            "Could not validate the selected agent bundle.",
            code=ErrorCode.INVALID_INPUT,
        ) from None
    if _has_credential_proxy(spec):
        raise OmnigentError(
            "Another user's agent configures a credential proxy. Select a different agent.",
            code=ErrorCode.FORBIDDEN,
        )


def _read_bundle_for_copy(artifact_store: ArtifactStore, location: str) -> bytes:
    try:
        return artifact_store.get(location)
    except KeyError as exc:
        _logger.warning(
            "agent bundle %s is missing from the artifact store; cannot copy it", location
        )
        raise OmnigentError(
            SESSION_AGENT_BUNDLE_MISSING_MESSAGE, code=ErrorCode.SESSION_AGENT_MISSING
        ) from exc


def validate_cross_user_agent(
    agent: Agent, user_id: str | None, artifact_store: ArtifactStore | None
) -> None:
    """Check the selected bundle before creating a session or changing agent ownership."""
    if not agent_needs_own_copy(agent, user_id):
        return
    if artifact_store is None:
        raise OmnigentError("Artifact store not configured", code=ErrorCode.INTERNAL_ERROR)
    _validate_credential_proxy_for_adoption(
        _read_bundle_for_copy(artifact_store, agent.bundle_location)
    )


def copy_agent_bundle(
    artifact_store: ArtifactStore,
    location: str,
    new_agent_id: str,
    *,
    redacted_name: str | None = None,
    operator_authored: bool = False,
    cross_user: bool = False,
    data: bytes | None = None,
) -> str:
    """Store a copy of the bundle at *location* under *new_agent_id*; return its location.

    *data* supplies the bundle bytes a caller already read, so one read can
    serve a check made before the copy; the store is still used for the put.
    """
    if data is None:
        data = _read_bundle_for_copy(artifact_store, location)
    if redacted_name is not None:
        data = redacted_agent_bundle(redacted_name, data, operator_authored=operator_authored)
    elif cross_user:
        _validate_credential_proxy_for_adoption(data)
    new_location = bundle_location(new_agent_id, data)
    artifact_store.put(new_location, data)
    return new_location


def agent_for_user(
    agent_store: AgentStore,
    artifact_store: ArtifactStore | None,
    agent: Agent,
    user_id: str | None,
) -> Agent:
    """Return the agent a new session or schedule of *user_id* binds: *agent* itself,
    or a new copy *user_id* owns (see :func:`agent_needs_own_copy`).

    Without an artifact store or user agent support there is nowhere to put a
    copy, so *agent* is returned as is.
    """
    if (
        artifact_store is None
        or not agent_store.supports_user_agents
        or not agent_needs_own_copy(agent, user_id)
    ):
        return agent
    copy_id = generate_agent_id()
    location = copy_agent_bundle(artifact_store, agent.bundle_location, copy_id, cross_user=True)
    return agent_store.create_user_agent(
        copy_id,
        agent.name,
        location,
        owner=user_id,
        # The copy is its new owner's own personal agent, out of every project.
        description=agent.description,
    )


def bundle_location(agent_id: str, bundle_bytes: bytes) -> str:
    """
    Compute a content-addressed artifact key for a bundle.

    :param agent_id: The agent's unique identifier,
        e.g. ``"ag_abc123"``.
    :param bundle_bytes: Raw bytes of the bundle.
    :returns: Artifact store key in the form
        ``"{agent_id}/{sha256_hex}"``.
    """
    digest = hashlib.sha256(bundle_bytes).hexdigest()
    return f"{agent_id}/{digest}"


def bundle_content_digest(bundle_bytes: bytes) -> str | None:
    """
    SHA-256 of the files a bundle extracts to, ignoring archive metadata.

    Tarballs of the same files hash alike even when their timestamps, owners, or
    member order differ (the CLI re-tars on every run), so this identifies an
    upload's content where :func:`bundle_location`'s byte hash cannot. Covers
    each entry's path, type, executable bit, and content or link target; a
    later entry for a path replaces an earlier one, as extraction does.

    :param bundle_bytes: Tarball already checked by :func:`validate_agent_bundle`.
    :returns: A 64-char hex digest, or ``None`` when the archive can't be read
        or holds an entry other than a file, directory, or link.
    """
    entries: dict[str, tuple[str, str]] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:*") as tar:
            for member in tar:
                path = posixpath.normpath(member.name)
                if path == ".":
                    continue
                if member.isfile():
                    data = tar.extractfile(member)
                    if data is None:
                        return None
                    kind = "x" if member.mode & 0o111 else "f"
                    entries[path] = (kind, hashlib.sha256(data.read()).hexdigest())
                elif member.isdir():
                    entries[path] = ("d", "")
                elif member.issym() or member.islnk():
                    entries[path] = ("s" if member.issym() else "h", member.linkname)
                else:
                    return None
    except (tarfile.TarError, OSError, EOFError, zlib.error):
        return None
    canonical = json.dumps(sorted(entries.items()), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def content_bundle_location(agent_id: str, bundle_bytes: bytes) -> str:
    """
    Artifact key for a bundle named by its content (:func:`bundle_content_digest`).

    A re-upload of the same files gets the same key, so comparing locations tells
    whether an agent's content changed. Falls back to :func:`bundle_location`.

    :param agent_id: The agent's id, e.g. ``"0f1a2b3c..."``.
    :param bundle_bytes: Tarball already checked by :func:`validate_agent_bundle`.
    :returns: ``"{agent_id}/{sha256_hex}"``.
    """
    digest = bundle_content_digest(bundle_bytes)
    if digest is None:
        return bundle_location(agent_id, bundle_bytes)
    return f"{agent_id}/{digest}"


def _blob_confirmed(artifact_store: ArtifactStore, location: str) -> bool:
    """
    Return whether the store confirms a blob at *location*.

    The check only lets a caller skip rewriting a content-addressed blob it
    already holds, so a failed check reads as unconfirmed: the rewrite is
    harmless, and its own failure is the one that should reach the caller.

    :returns: ``False`` when the blob is absent or the check failed.
    """
    try:
        return artifact_store.exists(location)
    except Exception:
        _logger.warning(
            "Could not confirm bundle %s in the artifact store; rewriting it",
            location,
            exc_info=True,
        )
        return False


# An MCP edit moves a row off its upload's content, so later uploads of that
# content take the next id; past this many edited rows they get fresh rows.
_UPLOADED_AGENT_ATTEMPTS = 3


def uploaded_agent_for(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    *,
    owner: str | None,
    spec: AgentSpec,
    bundle_bytes: bytes,
) -> Agent | None:
    """
    Return *owner*'s agent holding exactly this upload, creating it on first use.

    The id comes from owner, name, and content (:func:`uploaded_agent_id`), so
    every identical upload binds one row and concurrent ones collide on its
    primary key. A row whose bundle an MCP edit has changed no longer matches
    and is passed over for the next id, so a session always starts on the
    uploaded files.

    :param owner: Uploading user, or ``None`` on an auth-less server.
    :param spec: The upload's validated spec (its name and description).
    :param bundle_bytes: Tarball already checked by :func:`validate_agent_bundle`.
    :returns: The agent to bind, or ``None`` when the store has no user agents
        or the bundle can't be digested; the caller then creates a fresh row.
    """
    name = spec.name
    if name is None or not agent_store.supports_user_agents:
        return None
    digest = bundle_content_digest(bundle_bytes)
    if digest is None:
        return None
    for attempt in range(_UPLOADED_AGENT_ATTEMPTS):
        agent_id = uploaded_agent_id(owner, name, digest, attempt)
        location = f"{agent_id}/{digest}"
        agent = agent_store.get(agent_id)
        if agent is None:
            artifact_store.put(location, bundle_bytes)
            try:
                return agent_store.create_user_agent(
                    agent_id, name, location, owner=owner, description=spec.description
                )
            except IntegrityError:
                agent = agent_store.get(agent_id)  # a concurrent identical upload won
        if (
            agent is not None
            and agent.kind == "user"
            and agent.created_by == owner
            and agent.name == name
            and agent.bundle_location == location
        ):
            # The blob can vanish while the row survives (pruned artifacts, a DB
            # restored without its store); this upload holds the same files.
            if not _blob_confirmed(artifact_store, location):
                artifact_store.put(location, bundle_bytes)
            return agent
    return None
