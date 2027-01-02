"""Runner subprocess entry point.

Launched by the CLI when spawning the runner as a separate process.
Reads process wiring from environment variables set by the parent:
- ``RUNNER_SERVER_URL``: Omnigent server base URL for outbound calls
  (spec fetch, response resolution, and WS tunnel registration).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import gc
import hashlib
import json
import logging
import math
import os
import shutil
import signal
import sys
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import mkdtemp
from typing import TYPE_CHECKING, cast

import httpx
from fastapi import FastAPI

from omnigent._platform import IS_WINDOWS, normalize_interactive_shells
from omnigent.debug_logging import debug_event, runner_primary_session_id
from omnigent.inner import _proc
from omnigent.runner.busy_check import RunnerBusyCheck
from omnigent.runner.identity import RUNNER_AUTH_REJECTED_EXIT_CODE, RUNNER_SLICE_KEY_ENV_VAR
from omnigent.runner.session_requests import remember_session_host
from omnigent.runner.transports.ws_tunnel.serve import (
    RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX,
    RUNNER_TUNNEL_REJECTION_PREFIX,
    RunnerTunnelAuthRejectedError,
    _reauth_hint,
    _reset_recoverable_decline,
)
from omnigent.util.event_loop_watchdog import monitor_event_loop
from omnigent.util.threaded_auth import ThreadedAuth
from omnigent.version import VERSION

if TYPE_CHECKING:
    from types import FrameType, TracebackType

    from omnigent.inner.databricks_executor import _ReusedDatabricksTokenSource
    from omnigent.inner.datamodel import OSEnvSandboxSpec
    from omnigent.runner.native import ResolvedSpec
    from omnigent.runner.transports.ws_tunnel.serve import _ASGIApp
    from omnigent.spec.types import AgentSpec

_RUNNER_SERVER_URL_ENV_VAR = "RUNNER_SERVER_URL"
_RUNNER_PREWARM_SPEC_PATH_ENV_VAR = "RUNNER_PREWARM_SPEC_PATH"
# The runner advertises the omnigent version it is actually running (shared
# with the CLI/server/host) instead of a hard-coded placeholder.
_RUNNER_VERSION = VERSION
_RUNNER_CONFIG_HOME_ENV_VAR = "OMNIGENT_CONFIG_HOME"
_DEFAULT_RUNNER_IDLE_TIMEOUT_S = 60 * 60
_RUNNER_IDLE_MONITOR_MAX_POLL_INTERVAL_S = 60.0
_AUTH_DISCOVERY_RETRY_INTERVAL_S = 5.0
# The runner offloads short native-CLI/IPC ops via asyncio.to_thread. Python's
# default executor sizes to min(32, cpu+4) threads, which on a many-core host
# inflates RSS (thread stacks + glibc arenas) for little benefit. Cap it small.
_DEFAULT_RUNNER_THREADPOOL_MAX_WORKERS = 8
_RUNNER_THREADPOOL_MAX_WORKERS_ENV_VAR = "OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS"
# Backstop on how long a graceful (idle-reaper) shutdown waits for the tunnel
# to drain its session streams and complete its close handshake before we give
# up and tear it down anyway. Comfortably above serve_tunnel's own drain +
# close-handshake budgets (~10s combined) so a healthy remote round-trip
# finishes cleanly; a tunnel wedged past this is cancelled so shutdown can't
# hang forever.
_GRACEFUL_SHUTDOWN_TUNNEL_TIMEOUT_S = 15.0
# Re-mint a delegated runner's owner JWT this many seconds before it
# expires, so a live session's HTTP callbacks never present an expired
# token. Well under the server-side token TTL.
_MANAGED_MINT_REFRESH_SKEW_S = 300.0
# A rate-limited mint waits the larger of the server's Retry-After (up to its cap) and a
# jittered backoff that doubles per consecutive 429 from this start up to its cap.
_MINT_RATE_LIMIT_INITIAL_BACKOFF_S = 1.0
_MINT_RATE_LIMIT_MAX_BACKOFF_S = 60.0
_MINT_RATE_LIMIT_MAX_RETRY_AFTER_S = 120.0
# Callbacks wait up to this long, from a run's first 429, for a rate-limited mint
# (under the server's 60s wait for the runner to take a message).
_MINT_RATE_LIMIT_CALLBACK_WAIT_S = 45.0
# The backoff never holds the mint past this long before that wait ends, so a limit
# that lifts while callbacks wait still gets a mint in time.
_MINT_RATE_LIMIT_LAST_TRY_LEAD_S = 2.0
_logger = logging.getLogger(__name__)

# Module-level singleton set once at runner startup. All later
# _make_auth_token_factory() calls return this instance so every call site
# shares the proxy bearer, even after RUNNER_INITIAL_AUTH_TOKEN has been
# popped from the environment.
_runner_auth_factory: Callable[[], str | None] | None = None


def _host_interactive_shells_from_env() -> list[str] | None:
    """Read the host daemon's ordered shell inventory from runner wiring."""
    from omnigent.runner.identity import RUNNER_INTERACTIVE_SHELLS_ENV_VAR

    raw = os.environ.get(RUNNER_INTERACTIVE_SHELLS_ENV_VAR)
    if raw is None:
        return None
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return None
    shells = normalize_interactive_shells(decoded)
    return shells or None


def _apply_host_interactive_shells(spec: AgentSpec) -> None:
    """Replace a native wrapper's portable terminals with its host inventory."""
    from omnigent.native.native_coding_agents import (
        native_coding_agent_for_agent_name,
        native_shell_terminal_specs,
    )

    shells = _host_interactive_shells_from_env()
    if shells is None or native_coding_agent_for_agent_name(getattr(spec, "name", None)) is None:
        return
    spec.terminals = native_shell_terminal_specs(shells)


def _apply_host_sandbox_grants(spec: AgentSpec) -> None:
    """Add the host's ``runner.sandbox_grants`` to every sandbox the spec declares.

    Environments without a sandbox stay unsandboxed, and a grant kind the host does
    not list is left as authored (``None`` stays ``None``).
    """
    read_paths, write_paths = _load_runner_sandbox_grants_from_config()
    if not read_paths and not write_paths:
        return
    for sandbox in _spec_sandboxes(spec):
        # Sandboxes can be shared between environments, so skip paths already granted.
        if read_paths:
            current_reads = sandbox.read_paths or []
            sandbox.read_paths = [
                *current_reads,
                *(path for path in read_paths if path not in current_reads),
            ]
        current_writes = {grant.path for grant in sandbox.write_path_specs}
        added_writes = [path for path in write_paths if path not in current_writes]
        if added_writes:
            # Marked so an authored grant for the same resolved path keeps its mode.
            sandbox.write_paths = [*(sandbox.write_paths or []), *added_writes]
            sandbox.host_write_paths = [*(sandbox.host_write_paths or []), *added_writes]


@dataclass(frozen=True)
class _RunnerMtlsSource:
    """Validated host-configured mTLS identity from ``runner.credential_sources.mtls``."""

    cert_file: str
    key_file: str | None
    ca_file: str | None
    allowed_cidrs: tuple[str, ...]
    targets: frozenset[tuple[str, int]]


def _apply_host_credential_sources(spec: AgentSpec) -> None:
    """Resolve named ``mtls`` identities from host ``runner.credential_sources.mtls``."""
    import ipaddress

    from omnigent.inner.datamodel import MtlsCredentialEntry

    sandboxes_with_identities = [
        sandbox
        for sandbox in _spec_sandboxes(spec)
        if sandbox.credential_proxy is not None
        and any(entry.identity is not None for entry in sandbox.credential_proxy.mtls)
    ]
    if not sandboxes_with_identities:
        return
    mtls_sources = _load_runner_mtls_sources_from_config()
    for sandbox in sandboxes_with_identities:
        assert sandbox.credential_proxy is not None
        resolved_entries: list[MtlsCredentialEntry] = []
        for entry in sandbox.credential_proxy.mtls:
            if entry.identity is None:
                resolved_entries.append(entry)
                continue
            source = mtls_sources.get(entry.identity)
            if source is None:
                raise RuntimeError(
                    f"runner.credential_sources.mtls.{entry.identity} "
                    "is not configured on this host"
                )
            if (entry.host.lower(), entry.port) not in source.targets:
                raise RuntimeError(
                    f"mTLS target {entry.host}:{entry.port} is not allowed by "
                    f"runner.credential_sources.mtls.{entry.identity}"
                )
            if not entry.allowed_cidrs:
                effective_cidrs = source.allowed_cidrs
            else:
                # An empty host allowed_cidrs list means public-only; bundles may only narrow it.
                host_nets = tuple(ipaddress.ip_network(value) for value in source.allowed_cidrs)
                for spec_cidr in entry.allowed_cidrs:
                    spec_net = ipaddress.ip_network(spec_cidr)
                    if not any(
                        (
                            isinstance(spec_net, ipaddress.IPv4Network)
                            and isinstance(host_net, ipaddress.IPv4Network)
                            and spec_net.subnet_of(host_net)
                        )
                        or (
                            isinstance(spec_net, ipaddress.IPv6Network)
                            and isinstance(host_net, ipaddress.IPv6Network)
                            and spec_net.subnet_of(host_net)
                        )
                        for host_net in host_nets
                    ):
                        raise RuntimeError(
                            f"mTLS allowed_cidrs {spec_cidr!r} exceeds "
                            f"runner.credential_sources.mtls.{entry.identity} allowed_cidrs"
                        )
                effective_cidrs = entry.allowed_cidrs
            resolved_entries.append(
                MtlsCredentialEntry(
                    host=entry.host,
                    port=entry.port,
                    cert_file=source.cert_file,
                    key_file=source.key_file,
                    ca_file=source.ca_file,
                    allowed_cidrs=effective_cidrs,
                    identity=entry.identity,
                    enforce_destination_policy=True,
                )
            )
        sandbox.credential_proxy.mtls = resolved_entries


def _load_runner_mtls_sources_from_config() -> dict[str, _RunnerMtlsSource]:
    """Load named host mTLS identities from ``runner.credential_sources.mtls``."""
    from omnigent.inner.tcp_egress_policy import parse_allowed_cidrs
    from omnigent.spec.parser import _parse_credential_proxy_host_port

    raw_sources = _runner_config_section().get("credential_sources")
    if raw_sources is None:
        return {}
    if not isinstance(raw_sources, dict):
        raise RuntimeError("runner.credential_sources must be a mapping")
    raw_mtls = raw_sources.get("mtls")
    if raw_mtls is None:
        return {}
    if not isinstance(raw_mtls, dict):
        raise RuntimeError("runner.credential_sources.mtls must be a mapping")
    host_path_type = PureWindowsPath if IS_WINDOWS else PurePosixPath
    supported_fields = {"cert_file", "key_file", "ca_file", "allowed_cidrs", "targets"}
    result: dict[str, _RunnerMtlsSource] = {}
    for name, raw_entry in raw_mtls.items():
        label = f"runner.credential_sources.mtls.{name}"
        if not isinstance(name, str) or not name:
            raise RuntimeError("runner.credential_sources.mtls keys must be non-empty strings")
        if not isinstance(raw_entry, dict) or set(raw_entry) - supported_fields:
            raise RuntimeError(f"{label} must be a mapping with supported fields only")
        validated_paths: dict[str, str | None] = {}
        for field_name, required in (("cert_file", True), ("key_file", False), ("ca_file", False)):
            raw_path = raw_entry.get(field_name)
            if raw_path is None:
                if required:
                    raise RuntimeError(f"{label}.{field_name} must be an absolute path")
                validated_paths[field_name] = None
                continue
            if not isinstance(raw_path, str) or not host_path_type(raw_path).is_absolute():
                raise RuntimeError(f"{label}.{field_name} must be an absolute path")
            validated_paths[field_name] = raw_path
        cert_file = validated_paths["cert_file"]
        assert cert_file is not None
        key_file = validated_paths["key_file"]
        ca_file = validated_paths["ca_file"]
        allowed_cidrs = parse_allowed_cidrs(raw_entry.get("allowed_cidrs"), label=label)
        raw_targets = raw_entry.get("targets")
        if (
            not isinstance(raw_targets, list)
            or not raw_targets
            or any(not isinstance(item, str) for item in raw_targets)
        ):
            raise RuntimeError(f"{label}.targets must be a non-empty list of host[:port]")
        targets = frozenset(
            _parse_credential_proxy_host_port(item, field_path=f"{label}.targets")
            for item in raw_targets
        )
        result[name] = _RunnerMtlsSource(
            cert_file=cert_file,
            key_file=key_file,
            ca_file=ca_file,
            allowed_cidrs=allowed_cidrs,
            targets=targets,
        )
    return result


def _spec_sandboxes(spec: AgentSpec) -> Iterator[OSEnvSandboxSpec]:
    """Yield the sandboxes of an agent, its terminals, and all nested agents."""
    from omnigent.inner.datamodel import OSEnvSpec

    terminals = (spec.terminals or {}).values()
    for environment in [spec.os_env, *(terminal.os_env for terminal in terminals)]:
        if isinstance(environment, OSEnvSpec) and environment.sandbox is not None:
            yield environment.sandbox
    for sub_agent in spec.sub_agents:
        yield from _spec_sandboxes(sub_agent)


def _set_runner_auth_factory(factory: Callable[[], str | None] | None) -> None:
    """Set the runner-process auth factory singleton.

    Called once at startup so every subsequent :func:`_make_auth_token_factory`
    call returns this instance instead of building a new one. Exposed as a
    function rather than a bare module assignment so callers (including those
    running as ``__main__``, where the module object differs from the imported
    ``omnigent.runner._entry``) can set it on the canonical module.

    :param factory: The auth token factory to install as the singleton.
    """
    global _runner_auth_factory
    _runner_auth_factory = factory


def _server_url_from_env() -> str:
    """Return the required Omnigent server URL from the runner environment.

    :returns: Server base URL, e.g. ``"http://127.0.0.1:6767"``.
    :raises RuntimeError: If ``RUNNER_SERVER_URL`` is missing or
        empty.
    """
    server_url = os.environ.get(_RUNNER_SERVER_URL_ENV_VAR)
    if server_url is None or not server_url.strip():
        raise RuntimeError(
            f"{_RUNNER_SERVER_URL_ENV_VAR} is required for the runner WebSocket tunnel"
        )
    return server_url.strip()


def _runner_config_path() -> Path:
    """Return the global Omnigent config path visible to the runner.

    Respects :envvar:`OMNIGENT_CONFIG_HOME` for test isolation and
    subprocess consistency with the CLI/onboarding layer.

    :returns: Config path, e.g. ``Path("~/.omnigent/config.yaml")``.
    """
    config_home = os.environ.get(_RUNNER_CONFIG_HOME_ENV_VAR)
    if config_home:
        return Path(config_home).expanduser() / "config.yaml"
    return Path.home() / ".omnigent" / "config.yaml"


def _runner_config_section() -> dict[str, object]:
    """Return the ``runner`` mapping from the global config file.

    :returns: The ``runner`` mapping, or ``{}`` when the file, a top-level
        mapping, or the ``runner`` key is missing.
    :raises RuntimeError: If the file cannot be read or parsed, or
        ``runner`` is not a mapping.
    """
    import yaml

    path = _runner_config_path()
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(f"failed to read runner config from {path}: {exc}") from exc
    if not isinstance(raw, dict):
        return {}
    runner_cfg = raw.get("runner")
    if runner_cfg is None:
        return {}
    if not isinstance(runner_cfg, dict):
        raise RuntimeError("runner config must be a mapping")
    return runner_cfg


def _load_runner_idle_timeout_s_from_config() -> float:
    """Load the runner inactivity timeout from config.

    Reads ``runner.idle_timeout_s`` from the global config file. Missing
    config or missing key defaults to 1 hour. A value of ``0`` disables the
    inactivity watchdog. Negative, boolean, or non-numeric values fail loud
    during runner startup so the user does not get silently different
    lifecycle behavior than requested.

    :returns: Idle timeout in seconds, e.g. ``3600.0``. ``0.0`` disables
        the watchdog.
    :raises RuntimeError: If ``runner.idle_timeout_s`` is invalid.
    """
    raw_timeout = _runner_config_section().get("idle_timeout_s")
    if raw_timeout is None:
        return float(_DEFAULT_RUNNER_IDLE_TIMEOUT_S)
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise RuntimeError("runner.idle_timeout_s must be a non-negative number of seconds")
    timeout_s = float(raw_timeout)
    if timeout_s < 0:
        raise RuntimeError("runner.idle_timeout_s must be a non-negative number of seconds")
    return timeout_s


def _runner_threadpool_max_workers() -> int:
    """Load the runner's asyncio default-executor size.

    Reads ``runner.threadpool_max_workers`` from the global config file,
    overridable by ``OMNIGENT_RUNNER_THREADPOOL_MAX_WORKERS``. Missing config
    defaults to 8. Non-positive, boolean, or non-integer values fail loud so a
    misconfiguration surfaces at startup rather than silently reverting.

    :returns: Positive worker count for the runner threadpool.
    :raises RuntimeError: If the configured value is invalid.
    """
    raw_env = os.environ.get(_RUNNER_THREADPOOL_MAX_WORKERS_ENV_VAR)
    if raw_env is not None and raw_env.strip():
        try:
            workers = int(raw_env)
        except ValueError as exc:
            raise RuntimeError(
                f"{_RUNNER_THREADPOOL_MAX_WORKERS_ENV_VAR} must be a positive integer"
            ) from exc
        if workers < 1:
            raise RuntimeError(
                f"{_RUNNER_THREADPOOL_MAX_WORKERS_ENV_VAR} must be a positive integer"
            )
        return workers

    raw_workers = _runner_config_section().get("threadpool_max_workers")
    if raw_workers is None:
        return _DEFAULT_RUNNER_THREADPOOL_MAX_WORKERS
    if isinstance(raw_workers, bool) or not isinstance(raw_workers, int) or raw_workers < 1:
        raise RuntimeError("runner.threadpool_max_workers must be a positive integer")
    return raw_workers


def _load_runner_sandbox_grants_from_config() -> tuple[list[str], list[str]]:
    """Load the host's extra sandbox grants from ``runner.sandbox_grants``.

    Uploaded bundles cannot grant host paths, so the trusted host lists them in its
    own config instead. Every entry must be an absolute path; ``~`` is rejected, and
    on Windows the path needs a drive or UNC share.

    :returns: ``(read_paths, write_paths)``, each deduplicated in config order and
        empty when not configured, e.g. ``(["/srv/example/repo/.git"], [])``.
    :raises RuntimeError: If ``runner.sandbox_grants`` is not a mapping, has an
        unknown key, or a field is not a list of absolute path strings.
    """
    raw_grants = _runner_config_section().get("sandbox_grants")
    if raw_grants is None:
        return [], []
    if not isinstance(raw_grants, dict):
        raise RuntimeError("runner.sandbox_grants must be a mapping")
    for key in raw_grants:
        if key not in ("read_paths", "write_paths"):
            raise RuntimeError(
                f"runner.sandbox_grants.{key} is not supported; expected read_paths or write_paths"
            )
    return (
        _runner_sandbox_grant_paths("read_paths", raw_grants.get("read_paths")),
        _runner_sandbox_grant_paths("write_paths", raw_grants.get("write_paths")),
    )


def _runner_sandbox_grant_paths(field: str, raw_paths: object) -> list[str]:
    """Validate one ``runner.sandbox_grants`` field as a list of absolute paths."""
    if raw_paths is None:
        return []
    if not isinstance(raw_paths, list):
        raise RuntimeError(f"runner.sandbox_grants.{field} must be a list of absolute paths")
    # On Windows, Python 3.12's os.path.isabs also accepts drive-less paths like \data.
    host_path_type = PureWindowsPath if IS_WINDOWS else PurePosixPath
    for path in raw_paths:
        if not isinstance(path, str) or not host_path_type(path).is_absolute():
            raise RuntimeError(
                f"runner.sandbox_grants.{field} entries must be absolute paths; got {path!r}"
            )
    return list(dict.fromkeys(raw_paths))


def _runner_last_activity(
    tunnel_activity_at: float,
    dispatch_activity_at: float | None,
    forwarder_post_at: float | None,
) -> float:
    """Return the newest runner-activity timestamp across the activity clocks.

    The tunnel clock covers server→runner request frames; the other two cover
    outbound native-forwarder event posts (tunnel-dispatched batches and
    direct HTTP posts), so a mirrored sub-agent that is still streaming keeps
    an otherwise idle runner alive. A clock that never fired passes ``None``.

    :param tunnel_activity_at: Last tunnel request-frame time (loop clock).
    :param dispatch_activity_at: Last acknowledged tunnel event-batch time.
    :param forwarder_post_at: Last native-forwarder POST round-trip time.
    :returns: The latest of the non-``None`` timestamps.
    """
    return max(
        stamp
        for stamp in (tunnel_activity_at, dispatch_activity_at, forwarder_post_at)
        if stamp is not None
    )


async def _run_inactivity_monitor(
    *,
    idle_timeout_s: float,
    get_last_activity: Callable[[], float],
    has_active_work: Callable[[], bool],
    request_shutdown: Callable[[], None],
    poll_interval_s: float | None = None,
) -> None:
    """Request runner shutdown after the configured idle window expires.

    The monitor only shuts down when there has been no real runner work for
    ``idle_timeout_s`` and no agent work is active. If the timeout expires
    while an agent turn is running, the monitor keeps waiting and exits soon
    after the active work clears unless new activity resets the timer.

    :param idle_timeout_s: Idle window in seconds, e.g. ``3600.0``. ``0``
        disables the monitor.
    :param get_last_activity: Callback returning the most recent real
        activity time from the event loop's monotonic clock.
    :param has_active_work: Callback returning whether delivery-critical
        work is outstanding (turns, live async tools, timers, approvals).
    :param request_shutdown: Callback that requests graceful runner shutdown.
    :param poll_interval_s: Optional test override for the monitor cadence,
        e.g. ``0.01``. ``None`` derives a bounded production cadence from
        ``idle_timeout_s``.
    :returns: None.
    """
    if idle_timeout_s <= 0:
        return
    loop = asyncio.get_running_loop()
    if poll_interval_s is None:
        poll_interval_s = min(
            _RUNNER_IDLE_MONITOR_MAX_POLL_INTERVAL_S,
            max(1.0, idle_timeout_s / 30.0),
        )
    while True:
        elapsed_s = loop.time() - get_last_activity()
        if elapsed_s >= idle_timeout_s:
            if has_active_work():
                await asyncio.sleep(poll_interval_s)
                continue
            _logger.info(
                "runner idle timeout reached after %.1fs with no active work; shutting down",
                elapsed_s,
                extra={"session_id": runner_primary_session_id()},
            )
            request_shutdown()
            return
        await asyncio.sleep(min(poll_interval_s, idle_timeout_s - elapsed_s))


class RunnerAuthRateLimitedError(httpx.RequestError):
    """The runner's token mint is rate limited, so the request was not sent.

    :param retry_after_s: Seconds until the mint may be retried, e.g. ``3.4``.
    :param limited_for_s: How long the mint has been rate limited, e.g. ``12.0``.
    """

    def __init__(self, retry_after_s: float, limited_for_s: float) -> None:
        super().__init__(
            f"runner token mint rate limited for {limited_for_s:.1f}s; "
            f"retry in {retry_after_s:.1f}s"
        )
        self.retry_after_s = retry_after_s
        self.limited_for_s = limited_for_s


class _RunnerDatabricksAuth(ThreadedAuth):
    """httpx Auth that mints a fresh Databricks OAuth token per request.

    Used by the runner's HTTP client for callbacks to the Omnigent server
    (agent-bundle downloads, response lookups, file APIs, idle
    notifications). Tokens are refreshed transparently so
    long-running sessions survive the 1-hour OAuth token lifetime.

    When no Databricks credentials are available (e.g. local
    unauthenticated servers), the auth flow is a no-op.
    """

    def __init__(
        self,
        factory: Callable[[], str | None] | None,
        server_url: str | None = None,
    ) -> None:
        """
        :param factory: Sync callable that returns a fresh bearer
            token, e.g. the return value of
            :func:`_make_auth_token_factory`. ``None`` disables
            auth (local unauthenticated servers).
        :param server_url: Omnigent server URL used to look up the ``?o=``
            workspace selector for the ``X-Databricks-Org-Id`` routing
            header. Defaults to ``RUNNER_SERVER_URL`` so existing callers
            (which pass only the factory) need no change.
        """
        self._factory = factory
        self._server_url = server_url or os.environ.get(_RUNNER_SERVER_URL_ENV_VAR)

    async def async_auth_flow(
        self,
        request: httpx.Request,
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        """Run :meth:`auth_flow`, first waiting out a rate-limited token mint.

        Nothing is sent while the mint is rate limited: the request waits until
        the mint may be retried. Once the mint has been limited for
        ``_MINT_RATE_LIMIT_CALLBACK_WAIT_S`` the request raises
        :class:`RunnerAuthRateLimitedError`.

        :param request: The outgoing httpx request.
        :yields: The authenticated request, then any retry :meth:`auth_flow` makes.
        """
        while True:
            flow = super().async_auth_flow(request)
            try:
                next_request = await anext(flow)
                break
            except RunnerAuthRateLimitedError as error:
                wait_left_s = _MINT_RATE_LIMIT_CALLBACK_WAIT_S - error.limited_for_s
                if wait_left_s <= 0:
                    raise
                await asyncio.sleep(min(error.retry_after_s, wait_left_s))
        try:
            while True:
                response = yield next_request
                next_request = await flow.asend(response)
        except StopAsyncIteration:
            return
        finally:
            await flow.aclose()

    def auth_flow(
        self,
        request: httpx.Request,
    ) -> Generator[httpx.Request, httpx.Response, None]:
        """Inject a fresh ``Authorization`` header before each request.

        Fails closed: when the factory is configured but returns no
        token (transient SDK failure), raises rather than silently
        sending an unauthenticated request. Retries once with a freshly
        minted token on either:

        - HTTP 401 (the standard "your bearer is invalid" response), or
        - a 3xx redirect whose ``Location`` points at the Databricks
          Apps OAuth login flow (``/oidc/`` or ``/.auth/``). The Apps
          front door does NOT return 401 for an expired bearer; it
          bounces the request to ``/oidc/oauth2/v2.0/authorize`` with
          a 302. Without this branch, every subsequent runner→AP
          callback after token expiry surfaces as a redirect that
          the caller treats as a hard error (e.g. MCP-proxy tool
          calls hang and "never resolve").

        :param request: The outgoing httpx request.
        :yields: The request with the auth header set, or
            unmodified when no factory is configured.
        :raises RunnerAuthRateLimitedError: When the factory has no token
            because its mint is rate limited.
        :raises httpx.RequestError: When the factory is configured
            but returns no token for another reason.
        """
        # Workspace routing: name the workspace or the request routes to the
        # account (the forwarder's POST /events otherwise 403s). Empty when
        # none recorded. Set once here; it persists across the retry yield.
        if self._server_url:
            from omnigent.cli_auth import databricks_request_headers
            from omnigent.session_host import REQUEST_HOST_EXTENSION

            request.headers.update(
                databricks_request_headers(
                    self._server_url, host_id=request.extensions.get(REQUEST_HOST_EXTENSION)
                )
            )
        if self._factory is not None:
            token, declined, rate_limit = _call_factory_with_declined(self._factory)
            if not token:
                if declined:
                    # The mint declined (400/404 no-auth, intermediary 5xx, or a
                    # pre-bearer 401/403): send bare, since failing closed here
                    # would brick every callback on a no-auth server.
                    response = yield request
                    if not _is_login_redirect_or_unauthorized(response):
                        return
                    # Rejected bare: the server needs auth, so re-mint after a
                    # recoverable decline; a 400/404 refusal must not re-probe.
                    if not _reset_recoverable_decline(self._factory):
                        return
                    token = self._factory()
                    if token:
                        request.headers["Authorization"] = f"Bearer {token}"
                        yield request
                    return
                if rate_limit is not None:
                    raise RunnerAuthRateLimitedError(*rate_limit)
                message = "Databricks token refresh returned no token"
                detail = getattr(self._factory, "failure_reason", None)
                raise httpx.RequestError(f"{message}: {detail}" if detail else message)
            request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if self._factory is None:
            return
        if _is_login_redirect_or_unauthorized(response):
            _invalidate_auth_token_factory(self._factory)
            token = self._factory()
            if token:
                request.headers["Authorization"] = f"Bearer {token}"
                yield request


def _is_login_redirect_or_unauthorized(response: httpx.Response) -> bool:
    """Return ``True`` when ``response`` is a re-auth signal.

    Treats both HTTP 401 and a 3xx redirect to the Databricks Apps
    OAuth login flow as a "the bearer is no good, mint a new one"
    signal. The Apps proxy returns 302→``/oidc/oauth2/v2.0/authorize``
    (with ``redirect_uri`` ending at ``/.auth/callback``) for expired
    bearers instead of the standard 401, so callers that only check
    for 401 silently fail.

    Returns ``False`` for unrelated 3xx (e.g. an application-level
    redirect to another resource) so the caller doesn't accidentally
    re-mint on every redirect.

    :param response: The httpx response to classify.
    :returns: ``True`` when the response indicates the request should
        be retried with a fresh token, ``False`` otherwise.
    """
    if response.status_code in (401, 403):
        # Databricks Apps returns 403 "Invalid Token" for an expired bearer
        # in addition to the 302→/oidc/ bounce; treat both as re-auth signals.
        return True
    if not response.is_redirect:
        return False
    location = response.headers.get("location", "")
    # Match the Apps front-door OAuth flow specifically. ``/oidc/`` is
    # the OAuth provider mount; ``/.auth/`` covers the callback path
    # (e.g. ``/.auth/callback``) the Apps proxy uses when stitching the
    # browser-style flow back together.
    return "/oidc/" in location or "/.auth/" in location


def _call_factory_with_declined(
    factory: Callable[[], str | None],
) -> tuple[str | None, bool, tuple[float, float] | None]:
    """Fetch a token, the factory's ``declined`` state and any mint rate limit as one snapshot.

    Factories that expose ``call_with_declined`` produce the pair atomically
    (under their own lock), so a concurrent decline-reset+mint can't leave a
    caller seeing ``(None, False)`` when a token exists or a decline is
    latched. ``call_with_rate_limit`` adds the mint's rate limit to that
    snapshot, so a concurrent mint can't clear it between reads. Plain
    factories fall back to two reads and report no rate limit.

    :param factory: Runner auth token factory.
    :returns: ``(token, declined, rate_limit)`` — the token (or ``None``),
        whether the factory has definitively declined, and
        ``(retry_after_s, limited_for_s)`` while its mint is rate limited.
    """
    with_rate_limit = getattr(factory, "call_with_rate_limit", None)
    if callable(with_rate_limit):
        return cast("tuple[str | None, bool, tuple[float, float] | None]", with_rate_limit())
    snapshot = getattr(factory, "call_with_declined", None)
    if callable(snapshot):
        token, declined = cast("tuple[str | None, bool]", snapshot())
        return token, declined, None
    return factory(), getattr(factory, "declined", False), None


def _invalidate_auth_token_factory(factory: Callable[[], str | None]) -> bool:
    """Invalidate a bootstrap token factory when it supports that operation.

    Ordinary token factories already return a fresh token on each call and
    expose no invalidation hook. A host-bootstrap factory holds its initial
    bearer until the server rejects it; invalidating switches the factory to
    the runner's existing refreshable credential path.

    :param factory: Runner auth token factory.
    :returns: ``True`` when a bootstrap token was invalidated.
    """
    invalidate = getattr(factory, "invalidate", None)
    if not callable(invalidate):
        return False
    return bool(invalidate())


class _InitialAuthTokenFactory:
    """Use a host bearer until rejection or a successful proactive refresh."""

    def __init__(self, token: str, server_url: str) -> None:
        """
        :param token: Current bearer obtained from the connected host.
        :param server_url: Omnigent server URL used by the fallback resolver.
        """
        self._initial_token: str | None = token
        self._last_initial_token: str = token  # retained for managed-mint proxy auth
        self._server_url = server_url
        self._fallback_factory: Callable[[], str | None] | None = None
        self._retry_discovery_at = 0.0
        self._no_credential_logged = False
        self._lock = threading.Lock()
        # Serializes renewal resolution, which runs outside ``_lock``.
        self._renewal_lock = threading.Lock()

    def __call__(self) -> str | None:
        """Return the host bearer or a token from the lazy local fallback."""
        with self._lock:
            return self._call_locked()

    def refresh(self) -> str | None:
        """Resolve renewal credentials without losing a usable bootstrap on failure.

        Resolution runs outside :attr:`_lock`: a reconnect that still has the
        usable bootstrap must not wait on a slow provider, including one whose
        renewal was cancelled. A failure keeps the bootstrap and, unlike a real
        rejection, emits no re-login error.
        """
        with self._lock:
            if self._initial_token is None:
                return self._call_locked()
            discovered = self._fallback_factory
        with self._renewal_lock:
            fallback, token = self._resolve_fallback(discovered)
        with self._lock:
            # Keep a source a concurrent rejection installed meanwhile.
            if self._fallback_factory is discovered:
                self._fallback_factory = fallback
            if token:
                self._initial_token = None
                self._no_credential_logged = False
        return token

    def _resolve_fallback(
        self, factory: Callable[[], str | None] | None
    ) -> tuple[Callable[[], str | None] | None, str | None]:
        """Discover the runner-local credential source if needed and ask it for a token.

        Reads only state fixed at construction, so :meth:`refresh` runs it unlocked.

        :param factory: The source discovered earlier, or ``None`` to discover one.
        :returns: The source to keep (``None`` when none exists) and its token.
        """
        if factory is None:
            factory = _make_auth_token_factory(
                self._server_url,
                _allow_initial_token=False,
                _proxy_bearer=self._last_initial_token,
            )
        token = factory() if factory is not None else None
        # Managed mint cannot renew itself when its proxy bearer expires —
        # the injected host bearer before a first mint, or the minted JWT
        # once a session outlives it. Re-resolve SDK/OIDC in the same call
        # so the request that hit the failure still gets a credential.
        if token is None and getattr(factory, "proxy_auth_failed", False):
            factory = _make_auth_token_factory(
                self._server_url,
                _allow_initial_token=False,
                _allow_delegated_mint=False,
            )
            token = factory() if factory is not None else None
        return factory, token

    def _call_locked(self) -> str | None:
        """Body of :meth:`__call__`, run under :attr:`_lock`.

        :returns: See :meth:`__call__`.
        """
        if self._initial_token is not None:
            return self._initial_token
        if self._fallback_factory is None and time.monotonic() < self._retry_discovery_at:
            return None
        self._fallback_factory, token = self._resolve_fallback(self._fallback_factory)
        if self._fallback_factory is None:
            self._retry_discovery_at = time.monotonic() + _AUTH_DISCOVERY_RETRY_INTERVAL_S
            if not self._no_credential_logged:
                self._no_credential_logged = True
                _logger.error(
                    "%s",
                    self._no_credential_reason(),
                    extra={"session_id": runner_primary_session_id()},
                )
        elif token:
            self._no_credential_logged = False
        return token

    def _no_credential_reason(self) -> str:
        """Describe the missing renewal credential and the re-login step."""
        return (
            "host bootstrap bearer expired and no SDK/OIDC credential is available "
            f"to renew it; {_reauth_hint(self._server_url)}"
        )

    @property
    def failure_reason(self) -> str | None:
        """Latest known reason no token was available, naming the re-login step when known."""
        with self._lock:
            if self._initial_token is not None:
                return None
            if self._fallback_factory is None:
                return self._no_credential_reason()
            return getattr(self._fallback_factory, "failure_reason", None)

    @property
    def declined(self) -> bool:
        """True when the inner fallback factory has definitively declined."""
        with self._lock:
            return self._declined_locked()

    def _declined_locked(self) -> bool:
        """Body of :attr:`declined`, run under :attr:`_lock`.

        :returns: See :attr:`declined`.
        """
        f = self._fallback_factory
        return getattr(f, "declined", False) and not getattr(f, "proxy_auth_failed", False)

    def call_with_declined(self) -> tuple[str | None, bool]:
        """Return ``(token, declined)`` as one atomic snapshot.

        :returns: The token (or ``None``) and whether the inner fallback
            factory has definitively declined, read under one lock
            acquisition so callers decide from a consistent state.
        """
        with self._lock:
            return self._call_locked(), self._declined_locked()

    @property
    def declined_by_server_error(self) -> bool:
        """True when the inner fallback factory's decline came from a 5xx."""
        with self._lock:
            return bool(getattr(self._fallback_factory, "declined_by_server_error", False))

    @property
    def declined_without_proxy_bearer(self) -> bool:
        """True when the inner fallback factory declined on a 401/403 it sent no bearer with."""
        with self._lock:
            return bool(getattr(self._fallback_factory, "declined_without_proxy_bearer", False))

    @property
    def sign_in_pending(self) -> bool:
        """True while the fallback credential source waits on an interactive sign-in."""
        with self._lock:
            if self._initial_token is not None:
                return False
            return bool(getattr(self._fallback_factory, "sign_in_pending", False))

    def reset_decline(self) -> None:
        """Clear the inner fallback factory's ``declined`` latch, if any."""
        with self._lock:
            reset = getattr(self._fallback_factory, "reset_decline", None)
            if callable(reset):
                reset()

    def invalidate(self) -> bool:
        """Invalidate the host bearer or the resolved fallback credential."""
        with self._lock:
            if self._initial_token is None:
                invalidate = getattr(self._fallback_factory, "invalidate", None)
                return bool(invalidate()) if callable(invalidate) else False
            self._initial_token = None
            _logger.info(
                "host bootstrap bearer rejected; resolving runner-local auth",
                extra={"session_id": runner_primary_session_id()},
            )
            return True


class _LocalAuthTokenFactory:
    """Mint tokens from the stored OIDC login, then the reused Databricks SDK auth."""

    def __init__(self, server_url: str | None, credential_deadline: float | None = None) -> None:
        """
        :param server_url: Server URL whose stored ``omnigent login`` token is used.
        :param credential_deadline: Optional monotonic deadline for policy-hook credentials.
        """
        self._server_url = server_url
        self._credential_deadline = credential_deadline
        self._sdk_token_source: _ReusedDatabricksTokenSource | None = None

    def __call__(self) -> str | None:
        """Return a fresh auth token.

        Checks the stored OIDC token first (from ``omnigent login``),
        then falls back to the reused Databricks SDK auth.

        :returns: Bearer token string, or ``None`` if no credentials
            are configured.
        """
        deadline = self._credential_deadline
        if self._server_url:
            from omnigent.cli_auth import (
                REFRESH_MIN_REMAINING_SECONDS,
                load_token,
                refresh_stored_token,
            )

            # Require enough remaining life that the token cannot lapse
            # mid-handshake; a token inside that window falls through to
            # the renewal path below rather than being used and rejected.
            oidc_token = load_token(
                self._server_url,
                min_remaining_seconds=REFRESH_MIN_REMAINING_SECONDS,
            )
            if oidc_token:
                return oidc_token
            # Renew from the login's refresh grant so an unattended host survives
            # session-JWT expiry; the tunnel rebuilds headers here on every reconnect.
            if deadline is None:
                refreshed = refresh_stored_token(self._server_url)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                refreshed = refresh_stored_token(self._server_url, lock_timeout=remaining)
            if refreshed:
                return refreshed
            if deadline is not None and time.monotonic() >= deadline:
                return None
            # Nothing to renew with: a near-expiry token that has NOT
            # actually lapsed still authenticates, so prefer it over
            # falling through to no credential at all.
            still_valid = load_token(self._server_url)
            if still_valid:
                return still_valid
        if self._sdk_token_source is None:
            # Optional SDK imports must not prevent delegated/OIDC recovery or
            # bypass the managed-mint fallback when the executor cannot load.
            from omnigent.inner.databricks_executor import _ReusedDatabricksTokenSource

            self._sdk_token_source = _ReusedDatabricksTokenSource(self._server_url)
        return self._sdk_token_source.current_token()

    @property
    def failure_reason(self) -> str | None:
        """Latest known reason no token was available, naming the re-login step when known."""
        if self._server_url:
            from omnigent.cli_auth import stored_token_status

            if stored_token_status(self._server_url) == "expired":
                return f"the stored login expired; {_reauth_hint(self._server_url)}"
        source = self._sdk_token_source
        return source.failure_reason if source is not None else None


def _make_auth_token_factory(
    server_url: str | None = None,
    *,
    _allow_initial_token: bool = True,
    _allow_delegated_mint: bool = True,
    _proxy_bearer: str | None = None,
    credential_deadline: float | None = None,
) -> Callable[[], str | None] | None:
    """Build a callable that mints fresh auth tokens.

    Resolution order:
      1. Host's current bearer, when injected for runner bootstrap. Local
         refreshable auth resolves on rejection or proactive tunnel renewal.
      2. Host-delegated runner token, when the host launch marker and
         binding token are present.
      3. Stored OIDC token from ``~/.omnigent/auth_tokens.json``
         (populated by ``omnigent login``), keyed by ``server_url``.
      4. Databricks OAuth token (refreshed via the SDK) — host-keyed
         when a Databricks Apps pointer record is stored for
         ``server_url`` (``omnigent login <apps-url>``), ambient
         otherwise.

    Returns ``None`` when no credentials are available.

    :param server_url: Server URL to look up the stored OIDC token
        for. When omitted, falls back to the ``RUNNER_SERVER_URL``
        env var — the runner subprocess always has this set, but
        non-runner callers (e.g. ``omnigent host``) must pass
        it explicitly or the OIDC token won't be discovered and the
        factory will silently fall through to the Databricks path.

    Used by:
    - :func:`serve_tunnel` for the WebSocket ``Authorization`` header
      (refreshed on each reconnect).
    - :class:`_RunnerDatabricksAuth` for the httpx client
      (refreshed on each HTTP callback to the Omnigent server).
    - ``omnigent/host/connect.py`` for the host tunnel's WS upgrade
      headers.

    :param credential_deadline: Optional monotonic deadline for policy-hook credentials.
        Other callers retain their existing refresh and lock behavior.
    :returns: A sync callable returning a bearer token string, or
        ``None`` when no refresh mechanism is available.
    """
    # Return the runner-process singleton when it has been set and no
    # caller-specific overrides are requested. This ensures every harness
    # setup or terminal-creation call made after runner startup reuses the
    # factory that already has the proxy bearer, rather than constructing a
    # fresh one after RUNNER_INITIAL_AUTH_TOKEN has been popped from env.
    # Also match when the caller explicitly passes the same URL the runner
    # was started with — in-runner helpers like native_policy_hook pass
    # server_url explicitly but still want the shared factory.
    _runner_url = os.environ.get(_RUNNER_SERVER_URL_ENV_VAR)
    if (
        _runner_auth_factory is not None
        and credential_deadline is None
        and _allow_initial_token
        and _allow_delegated_mint
        and _proxy_bearer is None
        and (server_url is None or server_url == _runner_url)
    ):
        return _runner_auth_factory
    resolved_server_url = server_url or os.environ.get(_RUNNER_SERVER_URL_ENV_VAR)

    # Consume the host bearer before any credential discovery. Removing it
    # from os.environ here ensures later harness/terminal children cannot
    # inherit it even if a spawn path bypasses the standard secret scrubber.
    from omnigent.runner.identity import (
        RUNNER_DELEGATED_AUTH_ENV_VAR,
        RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
    )

    # Behind the Databricks Apps proxy (header auth) the server cannot mint a
    # runner token and the proxy admits only the owner's own Databricks token,
    # so that launcher-refreshed bearer is the runner's credential, for its server only.
    from omnigent.util.proxy_bearer import (
        proxy_bearer_allowed_for,
        proxy_bearer_configured,
        read_proxy_bearer,
    )

    if (
        proxy_bearer_configured()
        and resolved_server_url
        and proxy_bearer_allowed_for(resolved_server_url)
    ):
        os.environ.pop(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, None)
        return lambda: read_proxy_bearer(resolved_server_url)

    initial_token = (
        os.environ.pop(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR, "").strip()
        if _allow_initial_token
        else ""
    )
    if initial_token and resolved_server_url:
        _logger.info(
            "using host-provided bearer for runner bootstrap",
            extra={"session_id": runner_primary_session_id()},
        )
        return _InitialAuthTokenFactory(initial_token, resolved_server_url)

    # Prefer the host-launched runner's owner-bound capability so user
    # credentials stay out of the runner and credential discovery is skipped.
    delegated_auth = os.environ.get(RUNNER_DELEGATED_AUTH_ENV_VAR, "").strip() == "1"
    binding_token = os.environ.get(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR, "").strip()
    # A binding token the server just refused to mint for (bare request), so
    # the managed fallback below doesn't resend the identical probe.
    refused_binding_token: str | None = None
    if _allow_delegated_mint and delegated_auth and resolved_server_url and binding_token:
        delegated_factory = _make_managed_mint_factory(
            resolved_server_url, binding_token, proxy_bearer=_proxy_bearer
        )
        if delegated_factory is not None:
            return delegated_factory
        if _proxy_bearer is None:
            refused_binding_token = binding_token

    factory = _LocalAuthTokenFactory(resolved_server_url, credential_deadline)

    # Probe once to check if a user credential is available.
    try:
        if factory() is not None:
            return factory
    except (ValueError, OSError, ImportError):
        pass

    if credential_deadline is not None and time.monotonic() >= credential_deadline:
        return None

    # Managed-sandbox fallback: no user credential resolved (no stored
    # OIDC token, no Databricks config), but a managed runner still holds
    # its tunnel binding token. Authenticate its HTTP callbacks (and the
    # tunnel bearer) with a short-lived owner JWT the server mints against
    # that binding token — refreshed on demand, so there is no static
    # credential at rest and no fixed session-length cap.
    if _allow_delegated_mint and resolved_server_url:
        try:
            fallback_binding_token = _runner_tunnel_binding_token_from_env()
        except RuntimeError:
            fallback_binding_token = None
        if fallback_binding_token is not None and fallback_binding_token != refused_binding_token:
            return _make_managed_mint_factory(resolved_server_url, fallback_binding_token)
    return None


def _make_managed_mint_factory(
    server_url: str,
    binding_token: str,
    *,
    proxy_bearer: str | None = None,
) -> Callable[[], str | None] | None:
    """Build a token factory that mints a managed runner's owner JWT.

    For a server-managed sandbox runner with no user credential of its
    own: mint a short-lived owner JWT from ``POST /v1/runners/{id}/token``,
    authenticated by the runner's tunnel binding token, and cache it in
    memory. The cached token is reused until it nears expiry, then
    re-minted — so a managed session runs arbitrarily long without its
    auth expiring (no fixed session-length cap), and no long-lived
    credential is ever written to the sandbox environment.

    The same factory feeds both the WS tunnel bearer and the httpx
    callback client (see :func:`_make_auth_token_factory` callers), so one
    credential authenticates every runner->server surface.

    :param server_url: Omnigent server base URL, e.g.
        ``"https://omnigent.example.com"``.
    :param binding_token: The runner's tunnel binding token (the sandbox's
        only credential), presented to the mint endpoint.
    :param proxy_bearer: Optional bearer to include on the mint request so
        an Apps proxy lets it through. Used when a host-injected initial
        bearer is available (the minted JWT takes over on subsequent
        refreshes).
    :returns: A sync callable returning a fresh owner JWT, or ``None`` only
        when the server *definitively* will not mint for this runner (HTTP
        400 no-auth/header mode, 404 older server without the endpoint, or a
        Databricks Apps OAuth redirect before the request reaches the app) —
        the runner then uses the legacy credential path. A *transient* probe
        failure still installs the factory, which re-mints on the next
        callback (so a blip at boot does not leave the runner unauthenticated
        until process restart). A probe 5xx (an intermediary answering for
        the mint endpoint) installs the factory with ``declined`` latched:
        callbacks go out bare, and a rejected bare request clears the latch
        and re-mints once the server recovers. If a post-install mint gets a
        definitive refusal, the factory latches ``declined`` and returns
        ``None`` thereafter, and :class:`_RunnerDatabricksAuth` falls back to
        bare requests. A post-install 401/403 with no still-valid cache
        latches ``proxy_auth_failed`` instead, which
        :class:`_InitialAuthTokenFactory` answers by re-resolving SDK/OIDC.
        A bearer-less 401/403 latches a recoverable ``declined``.
    """
    from omnigent.runner.identity import token_bound_runner_id

    runner_id = token_bound_runner_id(binding_token)
    mint_url = f"{server_url.rstrip('/')}/v1/runners/{runner_id}/token"

    # Construction probe. Decline to install the factory ONLY when the
    # server definitively will not mint for this runner — HTTP 400 (no auth
    # provider / header mode), 404 (an older server without the endpoint),
    # or an Apps OAuth redirect that happens before the request reaches
    # Omnigent. Every other outcome installs the factory: a success seeds
    # the cache; a transient failure (network blip, timeout) installs it
    # anyway so the next callback re-mints; a 5xx from an intermediary
    # installs it with declined latched so callbacks go bare but can
    # recover via reset_decline once the server is reachable again.
    factory = _ManagedMintTokenFactory(
        mint_url, server_url, binding_token, proxy_bearer=proxy_bearer
    )
    factory()
    if factory.declined and factory.declined_by_server_error:
        # An intermediary 5xx at boot: install the factory anyway, declined
        # latched. Callbacks go out bare, and a rejected bare request clears
        # the latch and re-mints once the server is reachable again —
        # dropping the factory here would lose that recovery path.
        return factory
    # A probe 401/403 still drops the factory, leaving the boot-time app and
    # tunnel clients bare; host launches bind the session before the runner starts.
    if factory.declined or factory.proxy_auth_failed:
        return None
    return factory


class _ManagedMintTokenFactory:
    """Callable that mints (and caches) a managed runner's owner JWT.

    Each call returns the cached JWT until it nears expiry, then re-mints
    via :func:`_mint_managed_owner_token`. When a mint gets a *definitive*
    refusal (HTTP 400 no-auth/header mode, 404 older server, an Apps OAuth
    redirect, or a 5xx from an intermediary before any successful mint), the
    :attr:`declined` latch is set and every subsequent call returns
    ``None`` without touching the network —
    :meth:`_RunnerDatabricksAuth.auth_flow` reads the latch to send bare
    requests instead of failing closed. The latch matters when the
    construction probe loses a boot race (a connection error installs the
    factory, then the first real mint learns the server never mints).

    A mint 401/403 with no still-valid cached token latches
    :attr:`proxy_auth_failed` instead: the credential presented to the proxy
    died (the seeded host bearer, or the minted JWT once a session outlives
    it), so callers should re-resolve SDK/OIDC rather than send bare requests.
    A bearer-less 401/403 may precede session binding, so it latches a
    recoverable :attr:`declined` and :attr:`declined_without_proxy_bearer`.

    A 429 is neither a refusal nor an auth failure: no mint is sent again
    until the server's ``Retry-After`` (or a jittered backoff that resets only
    after a successful mint) has passed. See :meth:`call_with_rate_limit`.
    """

    def __init__(
        self,
        mint_url: str,
        server_url: str,
        binding_token: str,
        *,
        proxy_bearer: str | None = None,
    ) -> None:
        """
        :param mint_url: Fully-qualified ``/v1/runners/{id}/token`` URL.
        :param server_url: Omnigent server base URL.
        :param binding_token: The runner's tunnel binding token.
        :param proxy_bearer: Optional bearer for the Apps proxy. Seeded with
            the host's initial bearer; replaced by the minted JWT after the
            first successful mint so the proxy sees a valid credential on
            every subsequent refresh.
        """
        self._mint_url = mint_url
        self._server_url = server_url
        self._binding_token = binding_token
        self._proxy_bearer = proxy_bearer
        self._cached_token: str | None = None
        self._cached_expires_at = 0.0
        # Serializes mint/latch state across concurrent callbacks so a
        # decline reset and a re-mint cannot interleave into duplicate
        # mints or a declined-latch alongside a freshly cached token.
        self._lock = threading.Lock()
        self.declined = False
        # True when ``declined`` was latched by an intermediary 5xx rather
        # than a genuine server refusal — that latch is recoverable via
        # :meth:`reset_decline`, so the factory stays installed.
        self.declined_by_server_error = False
        # Set when mint fails with 401/403 on the proxy bearer (not a server
        # refusal). Unlike ``declined``, this means the caller should try
        # another credential path (SDK/OIDC) rather than sending bare requests.
        self.proxy_auth_failed = False
        # True when ``declined`` was latched by a 401/403 sent without a proxy
        # bearer; recoverable via :meth:`reset_decline` like a 5xx decline.
        self.declined_without_proxy_bearer = False
        # While the mint is rate limited: the monotonic times before which no mint is
        # sent, and of the first 429 in this run. Both None otherwise.
        self._rate_limited_until: float | None = None
        self._rate_limited_since: float | None = None
        self._rate_limit_backoff_s = _MINT_RATE_LIMIT_INITIAL_BACKOFF_S

    def __call__(self) -> str | None:
        """Return a fresh owner JWT, or ``None``.

        :returns: The cached or freshly-minted JWT; ``None`` after a
            definitive server decline, a 5xx with no prior successful mint,
            or a 401/403 with no proxy bearer (sets :attr:`declined`), after
            a mint 401/403 with no still-valid cached token (sets
            :attr:`proxy_auth_failed`), or on a transient mint failure (a 429
            included) with no still-valid cached token.
        """
        with self._lock:
            return self._call_locked()

    def _call_locked(self) -> str | None:
        """Body of :meth:`__call__`, run under :attr:`_lock`.

        :returns: See :meth:`__call__`.
        """
        if self.declined:
            return None
        now = time.time()
        if (
            self._cached_token is not None
            and now < self._cached_expires_at - _MANAGED_MINT_REFRESH_SKEW_S
        ):
            return self._cached_token
        if self._rate_limited_until is not None and time.monotonic() < self._rate_limited_until:
            return self._still_valid_cached_token(now)
        rate_limited_since = self._rate_limited_since
        self._rate_limited_until = self._rate_limited_since = None
        try:
            token, expires_at = _mint_managed_owner_token(
                self._mint_url,
                self._server_url,
                self._binding_token,
                proxy_bearer=self._proxy_bearer,
            )
        except httpx.HTTPStatusError as exc:
            response = exc.response
            if response.status_code == 429:
                self._hold_after_rate_limit(response, rate_limited_since)
                return self._still_valid_cached_token(now)
            if (
                response.status_code in (400, 404)
                or response.is_server_error
                or (response.is_redirect and _is_login_redirect_or_unauthorized(response))
            ):
                # Only treat as a definitive refusal if we have never
                # successfully minted. A 400/404 mid-session (e.g. during an
                # IP ACL flip) is transient — the server already proved it
                # mints for this runner. A 5xx with no cache means an
                # intermediary (e.g. an Apps relay's Bad Gateway page) is
                # answering for the mint endpoint; latch declined so
                # callbacks go out bare instead of failing closed forever.
                if self._cached_token is None:
                    self.declined = True
                    self.declined_by_server_error = response.is_server_error
                    return None
                return self._still_valid_cached_token(now)
            if response.status_code in (401, 403):
                if self._proxy_bearer is None:
                    # A successful mint would have promoted a bearer, so
                    # nothing expired: the server will not mint for us yet.
                    self.declined = True
                    self.declined_without_proxy_bearer = True
                    return None
                # The proxy bearer is expired or invalid — the seeded host
                # bearer, or the minted JWT once a session outlives it. With
                # no still-valid cache left the mint loop cannot renew itself:
                # latch proxy_auth_failed so the caller re-resolves SDK/OIDC
                # instead of failing closed on every callback.
                cached = self._still_valid_cached_token(now)
                if cached is None:
                    self.proxy_auth_failed = True
                return cached
            return self._still_valid_cached_token(now)
        except (httpx.HTTPError, ValueError, KeyError, OSError):
            # Transient mint failure: keep serving the cached token while
            # it is still valid; otherwise report "no token" and let the
            # tunnel's / HTTP client's on-401 retry drive the next mint.
            return self._still_valid_cached_token(now)
        self._cached_token = token
        self._cached_expires_at = expires_at
        self._rate_limit_backoff_s = _MINT_RATE_LIMIT_INITIAL_BACKOFF_S
        # Promote the minted JWT to proxy bearer so subsequent refreshes
        # through the Apps proxy are authenticated with a valid credential.
        self._proxy_bearer = token
        return token

    def call_with_declined(self) -> tuple[str | None, bool]:
        """Return ``(token, declined)`` as one atomic snapshot.

        :returns: The token (or ``None``) and the ``declined`` latch, read
            under the same lock acquisition so callers decide from a
            consistent state.
        """
        with self._lock:
            return self._call_locked(), self.declined

    def call_with_rate_limit(self) -> tuple[str | None, bool, tuple[float, float] | None]:
        """Return ``(token, declined, rate_limit)`` as one atomic snapshot.

        :returns: The token (or ``None``), the ``declined`` latch, and, while
            the mint is rate limited, ``(retry_after_s, limited_for_s)``:
            seconds until the next mint may be sent (``0.0`` once due) and how
            long the mint has been limited; ``None`` otherwise.
        """
        with self._lock:
            token = self._call_locked()
            if self._rate_limited_until is None or self._rate_limited_since is None:
                return token, self.declined, None
            now = time.monotonic()
            limited = (max(0.0, self._rate_limited_until - now), now - self._rate_limited_since)
            return token, self.declined, limited

    def _hold_after_rate_limit(self, response: httpx.Response, since: float | None) -> None:
        """Hold the next mint until ``Retry-After``, else a jittered backoff that grows per 429.

        While callbacks still wait for this run of 429s, the backoff (never the hint)
        is cut short so one mint goes out just before their wait ends.

        :param response: The mint's 429 response.
        :param since: When this run of 429s began, or ``None`` for its first.
        """
        from omnigent.util.http_retry import bounded_retry_after_seconds, jittered_retry_delay

        hint = bounded_retry_after_seconds(
            response, fallback=0.0, max_delay=_MINT_RATE_LIMIT_MAX_RETRY_AFTER_S
        )
        delay = jittered_retry_delay(
            response, backoff=self._rate_limit_backoff_s, max_delay=_MINT_RATE_LIMIT_MAX_BACKOFF_S
        )
        if delay is None:  # A hint past the backoff cap holds the mint, up to its own cap.
            delay = hint
        now = time.monotonic()
        since = now if since is None else since
        last_try_at = since + _MINT_RATE_LIMIT_CALLBACK_WAIT_S - _MINT_RATE_LIMIT_LAST_TRY_LEAD_S
        if now < last_try_at:
            delay = max(hint, min(delay, last_try_at - now))
        self._rate_limited_since = since
        self._rate_limited_until = now + delay
        self._rate_limit_backoff_s = min(
            self._rate_limit_backoff_s * 2, _MINT_RATE_LIMIT_MAX_BACKOFF_S
        )

    def reset_decline(self) -> None:
        """Clear the ``declined`` latch so the next call re-attempts a mint.

        Used when a bare request is rejected with a re-auth signal: the
        server does require auth, so a decline latched by an intermediary
        5xx or a no-bearer 401/403 (rather than a genuine no-auth server)
        must not stick once the server will mint again.
        """
        with self._lock:
            self.declined = False
            self.declined_by_server_error = False
            self.declined_without_proxy_bearer = False

    def invalidate(self) -> bool:
        """Discard the cached JWT so the next call re-mints.

        Called when the server rejects the minted credential mid-session
        (e.g. a signing-key rotation revoked it); without this the cache
        still looks valid locally and is re-sent on every retry.

        :returns: ``True`` when a cached token was discarded.
        """
        with self._lock:
            if self._cached_token is None:
                return False
            self._cached_token = None
            self._cached_expires_at = 0.0
            return True

    def _still_valid_cached_token(self, now: float) -> str | None:
        """Return the cached token if it hasn't expired outright.

        :param now: Current epoch seconds.
        :returns: The cached token while still valid, else ``None``.
        """
        if self._cached_token is not None and now < self._cached_expires_at:
            return self._cached_token
        return None


def _mint_managed_owner_token(
    mint_url: str,
    server_url: str,
    binding_token: str,
    *,
    proxy_bearer: str | None = None,
) -> tuple[str, float]:
    """Mint one managed-runner owner JWT from the server.

    :param mint_url: Fully-qualified ``/v1/runners/{id}/token`` URL.
    :param server_url: Server base URL, used for the Databricks workspace
        routing header (``X-Databricks-Org-Id``) when applicable.
    :param binding_token: The runner's tunnel binding token, sent as the
        ``X-Omnigent-Runner-Tunnel-Token`` header to authenticate the mint.
    :param proxy_bearer: Optional bearer for a Databricks Apps proxy sitting
        in front of the Omnigent server. The proxy requires a valid
        ``Authorization`` header even on unauthenticated-to-Omnigent
        endpoints; the binding token alone is not enough to pass it.
    :returns: ``(jwt, expires_at_epoch_seconds)``.
    :raises httpx.HTTPError: On network failure or a non-2xx response.
    :raises KeyError: If the response is missing the expected fields.
    """
    from omnigent_client._http import is_loopback_url

    from omnigent.cli_auth import databricks_request_headers
    from omnigent.runner.identity import (
        OMNIGENT_INTERNAL_WS_ORIGIN,
        RUNNER_TUNNEL_TOKEN_HEADER,
    )

    headers = {
        "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
        RUNNER_TUNNEL_TOKEN_HEADER: binding_token,
        **databricks_request_headers(server_url, bearer_token=proxy_bearer),
    }
    with httpx.Client(timeout=10.0, trust_env=not is_loopback_url(server_url)) as client:
        response = client.post(mint_url, headers=headers)
        response.raise_for_status()
        payload = response.json()
    return payload["token"], float(payload["expires_at"])


def _runner_tunnel_binding_token_from_env() -> str | None:
    """Return the optional tunnel binding token from the environment.

    :returns: Secret token used to bind the WebSocket tunnel to its
        runner id, or ``None`` when the runner was started without
        per-tunnel binding.
    :raises RuntimeError: If the token env var is set but empty.
    """
    from omnigent.runner.identity import RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR

    token = os.environ.get(RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR)
    if token is None:
        return None
    if not token.strip():
        raise RuntimeError(f"{RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR} must not be empty")
    return token.strip()


def _runner_parent_pid_from_env() -> int | None:
    """Return the optional parent process id from the environment.

    CLI-spawned runners receive the server/CLI process id so they can
    exit when the owning process disappears. Manually started runners
    may omit this value and rely on signals for shutdown.

    :returns: Parent process id, e.g. ``12345``, or ``None`` when no
        parent watchdog should run.
    :raises RuntimeError: If the configured parent pid is empty,
        non-integer, or not positive.
    """
    from omnigent.runner.identity import RUNNER_PARENT_PID_ENV_VAR

    raw_parent_pid = os.environ.get(RUNNER_PARENT_PID_ENV_VAR)
    if raw_parent_pid is None:
        return None
    stripped = raw_parent_pid.strip()
    if not stripped:
        raise RuntimeError(f"{RUNNER_PARENT_PID_ENV_VAR} must not be empty")
    try:
        parent_pid = int(stripped)
    except ValueError as exc:
        raise RuntimeError(f"{RUNNER_PARENT_PID_ENV_VAR} must be an integer") from exc
    if parent_pid <= 0:
        raise RuntimeError(f"{RUNNER_PARENT_PID_ENV_VAR} must be a positive integer")
    return parent_pid


def _runner_host_owns_global_cleanup_from_env() -> bool:
    """Return whether the host daemon owns machine-global cleanup."""
    from omnigent.runner.identity import RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR

    return os.environ.get(RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR) == "1"


def _parent_process_is_alive(parent_pid: int) -> bool:
    """Return whether an OS process id is still alive.

    :param parent_pid: Parent process id, e.g. ``12345``.
    :returns: ``True`` when the process exists or is not visible due
        to permissions, otherwise ``False``.
    """
    # Not ``os.kill(parent_pid, 0)``: on Windows that maps to TerminateProcess
    # and would kill the parent rather than probe it.
    return _proc.process_alive(parent_pid)


def _parent_is_orphaned(parent_pid: int) -> bool:
    """Return whether this process has been orphaned by *parent_pid*.

    The runner is launched as a direct child of ``parent_pid``, so on POSIX
    ``getppid()`` equals it until the parent dies — at which point the OS
    reparents us to init / a subreaper and ``getppid()`` changes. That
    reparent signal is immune to PID reuse, which can otherwise make the
    liveness probe succeed against an unrelated process that recycled the
    dead parent's pid (seen on busy CI hosts).

    Windows has no reparenting, AND ``os.getppid()`` is unreliable there: the
    interpreter launcher in a venv breaks the parent link, so ``getppid()``
    does not match the spawning process. Using it would report the runner
    orphaned the instant it starts, tearing it down immediately. So on Windows
    rely solely on an explicit liveness probe of the passed-in ``parent_pid``.

    :param parent_pid: The launcher's process id, e.g. ``12345``.
    :returns: ``True`` once the parent is gone, otherwise ``False``.
    """
    if not IS_WINDOWS and os.getppid() != parent_pid:
        return True
    return not _parent_process_is_alive(parent_pid)


def _run_parent_death_killer(
    parent_pid: int,
    request_shutdown: Callable[[], None],
    *,
    adopted: threading.Event | None = None,
    finish_work: threading.Event | None = None,
    has_active_work: Callable[[], bool] | None = None,
    request_idle_shutdown: Callable[[], None] | None = None,
    poll_interval_s: float = 0.5,
    grace_s: float = 2.0,
    signal_wait_s: float = 2.0,
    idle_grace_s: float = _GRACEFUL_SHUTDOWN_TUNNEL_TIMEOUT_S + 5.0,
    finish_work_max_s: float = 1800.0,
    exit_fn: Callable[[int], None] = os._exit,
) -> None:
    """Force the runner to exit once its parent (host daemon) dies.

    Runs on a dedicated daemon thread, NOT the event loop: when the parent
    dies while a harness subprocess is mid-boot, the runner's own teardown
    removes the harness instance dir out from under it and the asyncio
    shutdown wedges the event loop — so an event-loop watchdog would never
    fire and the WS tunnel would stay open, leaving the server seeing the
    runner online forever. On detecting the parent's death this requests a
    graceful shutdown, then after *grace_s* hard-exits as a backstop. When
    graceful shutdown wins the race the process is already gone and this
    daemon thread dies with it, so the hard exit is a no-op in practice.

    When *adopted* is set the watch ends without tearing the runner down:
    the launcher (CLI) intentionally exited — e.g. the user detached from
    tmux — and wants this runner to keep serving the web UI.
    The CLI sets it (via the adopt signal) while it is still alive, so the
    flag is observed before the subsequent parent-death is detected.

    When *finish_work* is set (the host requested it on SIGHUP) and work is in
    flight, the runner keeps serving until *has_active_work* reports idle or
    *finish_work_max_s* passes; a finished runner then closes as idle.

    :param parent_pid: The launcher's process id to monitor, e.g.
        ``12345``.
    :param request_shutdown: Callback that triggers a graceful shutdown
        (e.g. setting the runner's stop event on the loop thread).
    :param adopted: Event set when the runner has been adopted; once set,
        the watcher returns without requesting shutdown. ``None`` disables
        adoption (watch until parent death).
    :param finish_work: Event set by :data:`RUNNER_FINISH_WORK_SIGNAL`;
        ``None`` disables finishing in-flight work.
    :param has_active_work: Whether an agent turn is still running.
    :param request_idle_shutdown: Clean idle close used once finished work
        drains; ``None`` falls back to *request_shutdown*.
    :param poll_interval_s: Seconds between parent-liveness probes, e.g.
        ``0.5``.
    :param grace_s: Seconds to allow graceful shutdown before the hard
        exit, e.g. ``2.0``.
    :param signal_wait_s: Seconds to wait for the finish-work signal to
        become visible after a parent death before falling back to a plain
        shutdown; kept separate from *grace_s* so the hard-exit backstop and
        the signal-visibility window tune independently.
    :param idle_grace_s: Grace before the hard exit after an idle close,
        covering the tunnel's graceful-close budget.
    :param finish_work_max_s: Bound on finishing in-flight work, e.g. ``1800``.
    :param exit_fn: Hard-exit function, defaults to :func:`os._exit`;
        injectable so tests can observe it without killing the runner.
    :returns: None.
    """
    while not _parent_is_orphaned(parent_pid):
        if adopted is not None and adopted.is_set():
            return
        time.sleep(poll_interval_s)
    # Parent is gone (or never set). Honor a late adopt that raced the
    # parent's exit so an intentional detach is never torn down.
    if adopted is not None and adopted.is_set():
        return
    if (
        finish_work is not None
        and has_active_work is not None
        and _work_still_active(has_active_work)
        and _await_finish_work_signal(finish_work, signal_wait_s)
    ):
        _logger.info(
            "parent process hung up with work in flight; finishing it before exiting",
            extra={"session_id": runner_primary_session_id()},
        )
        deadline = time.monotonic() + finish_work_max_s
        while _work_still_active(has_active_work):
            if time.monotonic() >= deadline:
                _logger.warning(
                    "runner exiting: in-flight work did not finish within %.0fs "
                    "after the parent process hung up",
                    finish_work_max_s,
                    extra={"session_id": runner_primary_session_id()},
                )
                break
            time.sleep(poll_interval_s)
        else:
            if request_idle_shutdown is not None:
                request_shutdown = request_idle_shutdown
                grace_s = idle_grace_s
    request_shutdown()
    time.sleep(grace_s)
    # The hard exit is a backstop reached only when graceful shutdown did not
    # finish within the grace window; record it since os._exit skips the
    # exit-reason logging in _run_tunnel_from_env's finally block. The file
    # handler flushes per record, so this lands even though os._exit follows.
    _logger.warning(
        "runner exiting: parent process died and graceful shutdown did not "
        "complete within %.1fs; forcing hard exit",
        grace_s,
        extra={"session_id": runner_primary_session_id()},
    )
    # os._exit skips buffer flushing, so flush logs first for diagnosability.
    with contextlib.suppress(Exception):
        sys.stderr.flush()
    exit_fn(0)


def _work_still_active(has_active_work: Callable[[], bool]) -> bool:
    """Probe loop-owned work state from a thread; a racing mutation counts as active."""
    try:
        return bool(has_active_work())
    except Exception:  # noqa: BLE001 — a racing probe failure keeps the watchdog alive
        return True


def _await_finish_work_signal(finish_work: threading.Event, signal_wait_s: float) -> bool:
    """Wait briefly for the finish-work signal after a parent death.

    The signal is delivered through the event loop, which can lag the
    parent-death probe. A busy runner must not be torn down before a
    just-delivered hangup request becomes visible; a plain crash (no signal)
    only waits out this short window before the normal shutdown proceeds.
    """
    return finish_work.wait(timeout=signal_wait_s)


def _runner_workspace_from_env() -> Path | None:
    """Return the optional CLI launch workspace from runner process wiring.

    :returns: The absolute local workspace path passed by the CLI,
        or ``None`` when this runner was launched without workspace
        affinity.
    :raises RuntimeError: If the workspace env var is set but empty.
    """
    from omnigent.runner.identity import RUNNER_WORKSPACE_ENV_VAR

    raw = os.environ.get(RUNNER_WORKSPACE_ENV_VAR)
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        raise RuntimeError(f"{RUNNER_WORKSPACE_ENV_VAR} must not be empty")
    return Path(stripped).expanduser().resolve()


def _runner_isolate_session_from_env() -> bool:
    """Return ``True`` when ``OMNIGENT_RUNNER_ISOLATE_SESSION`` is ``"1"``.

    See :data:`RUNNER_ISOLATE_SESSION_ENV_VAR` for the contract.
    """
    from omnigent.runner.identity import RUNNER_ISOLATE_SESSION_ENV_VAR

    return os.environ.get(RUNNER_ISOLATE_SESSION_ENV_VAR, "").strip() == "1"


def _agent_cache_dest(spec_cache_root: Path, agent_id: str, version: str) -> Path:
    """
    Compute the cache directory for an agent bundle, contained to the root.

    ``agent_id`` and the version header are server-provided but treated as
    untrusted path components: path separators are stripped and the result is
    verified to stay within *spec_cache_root* so a crafted id/version cannot
    traverse out of the cache root (defense-in-depth against path injection).

    :param spec_cache_root: Runner-local cache root for extracted bundles,
        e.g. ``Path("/tmp/runner-specs-xyz")``.
    :param agent_id: Opaque agent identifier, e.g. ``"ag_abc123"``.
    :param version: Bundle revision: the ``X-Agent-Version`` header and a
        content digest, e.g. ``"3-1f2e3d4c5b6a7980"``.
    :returns: The resolved cache directory, guaranteed inside
        *spec_cache_root*.
    :raises RuntimeError: If the computed path escapes *spec_cache_root*.
    """
    cache_key = f"{agent_id}-v{version}".replace("/", "_").replace("\\", "_")
    cache_root = spec_cache_root.resolve()
    dest = (cache_root / cache_key).resolve()
    if not dest.is_relative_to(cache_root):
        raise RuntimeError(f"spec_resolver: unsafe agent cache path for {agent_id!r}")
    return dest


class _SessionSpecWorkdirs:
    """Extraction directories leased by each session, removed when the session is deleted."""

    def __init__(self) -> None:
        self._workdirs: dict[str, set[Path]] = {}

    def lease(self, session_id: str) -> set[Path]:
        return self._workdirs.setdefault(session_id, set())

    async def retain(self, session_id: str, lease: set[Path], workdir: Path) -> bool:
        """Keep *workdir* for *session_id*; discard it if the session was released meanwhile."""
        if self._workdirs.get(session_id) is not lease:
            await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
            return False
        lease.add(workdir)
        return True

    async def release(self, session_id: str) -> None:
        workdirs = self._workdirs.pop(session_id, set())
        for workdir in workdirs:
            await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)

    async def discard(self, session_id: str, workdir: Path) -> None:
        """Remove one extraction *session_id* no longer uses, keeping its others."""
        lease = self._workdirs.get(session_id)
        if lease is None or workdir not in lease:
            return
        lease.discard(workdir)
        await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)


def _session_spec_resolver(
    server_client: httpx.AsyncClient,
    spec_cache: _AgentSpecCache,
    workdirs: _SessionSpecWorkdirs,
) -> Callable[[str, str | None], Awaitable[ResolvedSpec | None]]:
    """
    Build the runner's resolver that fetches and extracts a session's agent bundle.

    :param server_client: Client for the Omnigent server's API.
    :param spec_cache: The runner's bundle extraction cache.
    :param workdirs: Per-session leases on the extracted directories.
    :returns: ``spec_resolver(agent_id, session_id)``.
    """

    async def spec_resolver(agent_id: str, session_id: str | None = None) -> ResolvedSpec | None:
        """
        Fetch agent spec from the Omnigent server, extract under the
        runner's stable spec cache, and return the parsed
        :class:`AgentSpec`.

        When *session_id* is provided, uses the session-scoped
        ``GET /v1/sessions/{id}/agent/contents`` endpoint. Falls
        back to ``GET /api/agents/{id}/contents`` when session_id
        is ``None``.

        Returns ``None`` only on 404. Other HTTP statuses and
        failures (network, extraction, parse) raise.

        :param agent_id: Opaque agent identifier from the
            response-create body.
        :param session_id: Session identifier, e.g.
            ``"conv_abc123"``. ``None`` for legacy callers.
        :returns: The parsed :class:`AgentSpec`, or ``None`` if
            the server doesn't have the agent.
        """
        lease = workdirs.lease(session_id) if session_id is not None else None
        resolved = await _resolve_agent_spec_from_server(
            server_client,
            spec_cache,
            agent_id,
            session_id=session_id,
        )
        if (
            resolved is not None
            and resolved.workdir is not None
            and lease is not None
            and session_id is not None
        ):
            if not await workdirs.retain(session_id, lease, resolved.workdir):
                return None
        return resolved

    return spec_resolver


class AgentSpecFetchError(RuntimeError):
    """The session's agent bundle could not be retrieved after a transient failure."""


class _AgentSpecCache:
    """Serialize worker-owned bundle loading and shutdown for one runner."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._admission = asyncio.Lock()
        self._lock = threading.Lock()
        self._closed = False
        self._policy_modules: tuple[str, ...] | None = None

    async def resolve(self, response: httpx.Response, agent_id: str) -> ResolvedSpec:
        """Queue before occupying a worker, and retain admission through cancellation."""
        await self._admission.acquire()
        worker = asyncio.create_task(asyncio.to_thread(self._load, response, agent_id))
        worker.add_done_callback(self._load_finished)
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            worker.add_done_callback(self._discard_cancelled_result)
            raise

    def _load_finished(self, worker: asyncio.Task[ResolvedSpec]) -> None:
        self._admission.release()
        if not worker.cancelled():
            worker.exception()

    def _discard_cancelled_result(self, worker: asyncio.Task[ResolvedSpec]) -> None:
        """Remove the extraction of a resolution whose caller was cancelled."""
        if worker.cancelled() or worker.exception() is not None:
            return
        resolved = worker.result()
        if resolved.workdir is not None:
            shutil.rmtree(resolved.workdir, ignore_errors=True)

    def _load(self, response: httpx.Response, agent_id: str) -> ResolvedSpec:
        """Keep cache mutation owned until the worker ends, even after cancellation."""
        with self._lock:
            if self._closed:
                raise RuntimeError("spec_resolver: agent bundle cache is closed")
            self._register_policy_modules(_policy_modules_from_response(response))
            return _load_agent_spec_bundle(self.root, response, agent_id)

    def _register_policy_modules(self, modules: tuple[str, ...]) -> None:
        """Match the registry to the server's module list; no list means no custom handlers."""
        if modules == self._policy_modules:
            return
        from omnigent.policies.registry import load_registry

        load_registry(extra_modules=list(modules))
        self._policy_modules = modules

    def close(self) -> None:
        """Retire the cache before deleting it so queued workers cannot recreate it."""
        with self._lock:
            self._closed = True
            shutil.rmtree(self.root, ignore_errors=True)


def _policy_modules_from_response(resp: httpx.Response) -> tuple[str, ...]:
    """Decode the server's configured policy modules; an absent header yields none."""
    from omnigent.policies.registry import POLICY_MODULES_HEADER

    raw = resp.headers.get(POLICY_MODULES_HEADER)
    if raw is None:
        return ()
    try:
        decoded = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("spec_resolver: malformed policy modules header") from exc
    if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
        raise RuntimeError("spec_resolver: malformed policy modules header")
    return tuple(decoded)


def _load_agent_spec_bundle(
    spec_cache_root: Path, resp: httpx.Response, agent_id: str
) -> ResolvedSpec:
    """Extract and load a fresh bundle while the runner's worker lock is held."""
    from omnigent.automations_availability import (
        AUTOMATIONS_HEADER,
        SPACES_HEADER,
        USER_INBOX_HEADER,
        without_scheduled_task_tools,
        without_space_tools,
        without_user_inbox_tools,
    )
    from omnigent.mcp_selection import MCP_SELECTION_HEADER, selected_mcp_spec
    from omnigent.memory_availability import (
        MEMORY_HEADER,
        MEMORY_OPT_OUT_HEADER,
        MEMORY_PREFERENCE_HEADER,
        MEMORY_SEARCH_HEADER,
        with_memory_preference,
        without_memory_search,
        without_memory_tools,
    )
    from omnigent.policies.registry import LOCAL_SINGLE_USER_HEADER
    from omnigent.runner.native import ResolvedSpec
    from omnigent.spec import load

    # Only operator-authored bundles may expand the runner's environment.
    # Missing or unknown provenance stays tenant-scoped.
    session_scoped_header = resp.headers.get("X-Agent-Session-Scoped", "true").strip().lower()
    expand_env = session_scoped_header == "false"
    # The bundle identity names the directory for diagnostics only. Every fetch
    # extracts into a new directory, so files left by earlier resolutions are never parsed.
    version = resp.headers.get("X-Agent-Version", "0")
    digest = hashlib.sha256(resp.content).hexdigest()[:16]
    cache_key = _agent_cache_dest(spec_cache_root, agent_id, f"{version}-{digest}")
    spec_cache_root.mkdir(parents=True, exist_ok=True)
    dest = Path(mkdtemp(prefix=f"{cache_key.name}-", dir=spec_cache_root))
    try:
        # An older runner may not support sub-agents validated by a newer server.
        # Same rule as the server: only tenant bundles on a multi-user server are checked.
        local_single_user = resp.headers.get(LOCAL_SINGLE_USER_HEADER) == "1"
        enforce_handler_allowlist = not expand_env and not local_single_user
        spec = load(
            resp.content,
            dest=dest,
            expand_env=expand_env,
            enforce_handler_allowlist=enforce_handler_allowlist,
            prune_invalid_sub_agents=True,
        )
        spec = selected_mcp_spec(spec, json.loads(resp.headers.get(MCP_SELECTION_HEADER, "{}")))
        # Older servers send no header; keep the tools there, as before.
        if resp.headers.get(AUTOMATIONS_HEADER) == "0":
            spec = without_scheduled_task_tools(spec)
        # Servers that predate the Inbox routes send no header either, so the Inbox
        # tools need the server to turn them on.
        if resp.headers.get(USER_INBOX_HEADER) != "1":
            spec = without_user_inbox_tools(spec)
        # Only a server with spaces on sends "1"; older ones send nothing.
        if resp.headers.get(SPACES_HEADER) != "1":
            spec = without_space_tools(spec)
        if resp.headers.get(MEMORY_HEADER) != "1":
            spec = without_memory_tools(
                spec, opted_out=resp.headers.get(MEMORY_OPT_OUT_HEADER) == "1"
            )
        if resp.headers.get(MEMORY_SEARCH_HEADER) != "1":
            spec = without_memory_search(spec)
        if resp.headers.get(MEMORY_PREFERENCE_HEADER) == "1":
            spec = with_memory_preference(spec)
        _apply_host_interactive_shells(spec)
        # After the shells hook so replaced native-wrapper terminals get the grants too.
        _apply_host_sandbox_grants(spec)
        _apply_host_credential_sources(spec)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return ResolvedSpec(spec=spec, workdir=dest)


async def _resolve_agent_spec_from_server(
    server_client: httpx.AsyncClient,
    spec_cache: _AgentSpecCache,
    agent_id: str,
    session_id: str | None = None,
) -> ResolvedSpec | None:
    """
    Fetch, cache, and parse one agent spec bundle from the Omnigent server.

    :param server_client: HTTP client pointed at the Omnigent server,
        e.g. base URL ``"http://127.0.0.1:6767"``.
    :param spec_cache: Runner-owned bundle cache with serialized worker access.
    :param agent_id: Opaque agent identifier to fetch, e.g.
        ``"ag_abc123"``.
    :param session_id: Session identifier used to fetch the bundle
        via the session-scoped endpoint, e.g. ``"conv_abc123"``.
        ``None`` means the runner cannot resolve the session-scoped
        bundle and returns ``None``.
    :returns: The parsed :class:`AgentSpec` plus its extracted bundle
        directory, or ``None`` when the server returns 404 for the
        requested agent.
    :raises AgentSpecFetchError: For transport errors, credential failures, 5xx
        responses or a rate limit that outlasts the wait.
    :raises RuntimeError: For other non-200 responses or a redacted bundle.
    """
    from omnigent.automations_availability import (
        ACCEPTED_TOOL_GROUPS_HEADER,
        NEGOTIATED_TOOL_GROUPS,
    )
    from omnigent.inner.databricks_executor import DatabricksAuthError
    from omnigent.mcp_selection import MCP_SELECTION_HEADER
    from omnigent.util.http_retry import wait_out_rate_limits

    if session_id is None:
        _logger.warning(
            "spec_resolver called without session_id for agent %s; "
            "cannot resolve without session context",
            agent_id,
        )
        return None
    path = f"/v1/sessions/{session_id}/agent/contents"
    # Every runner re-initializes its sessions when the server restarts, and the
    # resulting burst gets throttled. A 429 is waited out for up to a minute: longer
    # than the server waits for session init, but a turn's own fetch rides it out.
    try:
        resp = await wait_out_rate_limits(
            lambda: server_client.get(
                path,
                headers={
                    MCP_SELECTION_HEADER: "1",
                    # This runner parses every group, so the bundle comes as written.
                    ACCEPTED_TOOL_GROUPS_HEADER: ",".join(sorted(NEGOTIATED_TOOL_GROUPS)),
                },
            )
        )
    except (httpx.TransportError, DatabricksAuthError) as error:
        raise AgentSpecFetchError(
            f"spec_resolver: GET {path} failed ({type(error).__name__})"
        ) from error
    if resp.status_code == 404:
        _logger.info(
            "spec_resolver: GET %s returned 404 for missing agent",
            path,
            extra={"session_id": session_id},
        )
        return None
    if resp.status_code != 200:
        message = f"spec_resolver: GET {path} failed with HTTP {resp.status_code}"
        if resp.is_server_error or resp.status_code == 429:
            raise AgentSpecFetchError(message)
        raise RuntimeError(message)
    if resp.headers.get("X-Agent-Bundle-Redacted", "false").strip().lower() != "false":
        raise RuntimeError(
            f"spec_resolver: GET {path} returned a redacted agent bundle; "
            "the runner's credentials lack edit access to the session"
        )
    return await spec_cache.resolve(resp, agent_id)


def create_app(
    auth_token_factory: Callable[[], str | None] | None = None,
    *,
    auth_resolved: bool = False,
) -> FastAPI:
    """Factory for the runner FastAPI app exposing the harness-contract subset.

    :param auth_token_factory: Pre-built server bearer factory to reuse for the
        HTTP client and native terminal helpers, e.g. the delegated factory
        ``_run_tunnel_from_env`` already built for the WS tunnel. When ``None``,
        the app builds its own unless *auth_resolved* is set.
    :param auth_resolved: Whether *auth_token_factory* is the caller's
        finished credential resolution, so ``None`` means "no credentials"
        rather than "resolve again" (which would re-probe the same endpoints).
    :returns: A runner FastAPI app exposing the harness-contract subset.
    """
    from omnigent.cli_auth import open_server_client
    from omnigent.runner.app import create_runner_app
    from omnigent.runner.identity import (
        EXECUTION_SOURCE_ENV_VAR,
        OMNIGENT_INTERNAL_WS_ORIGIN,
        OMNIGENT_SESSION_ENV_VALUE,
        OMNIGENT_SESSION_ENV_VAR,
        RUNNER_ID_ENV_VAR,
        RUNNER_TUNNEL_TOKEN_HEADER,
        get_stable_runner_id,
    )
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    server_url = _server_url_from_env()
    runner_workspace = _runner_workspace_from_env()
    isolate_session = _runner_isolate_session_from_env()
    # Stable runner UUID, persisted so resume works across
    # restarts (§5 "Persistence" in RUNNER.md).
    _runner_id = get_stable_runner_id()
    os.environ[RUNNER_ID_ENV_VAR] = _runner_id
    # Stamp the Omnigent session marker into the runner's environment so
    # every process this runner spawns can detect it is running inside an
    # Omnigent agent session, the way Claude Code sets CLAUDE_CODE and
    # Codex sets CODEX. Harness workers inherit it (the process manager
    # merges os.environ), native CLI terminals copy os.environ, and the
    # claude-sdk SDK merges os.environ. The deny-by-default env scrubbers
    # (os_env, codex, pi) allowlist it so it survives their scrub.
    os.environ[OMNIGENT_SESSION_ENV_VAR] = OMNIGENT_SESSION_ENV_VALUE
    from omnigent.runner.resource_registry import SCHEDULED_TASK_ID_ENV_VAR

    # Only the server's per-session values may reach a harness, never ones this
    # runner inherited (for example from a session that launched it).
    os.environ.pop(EXECUTION_SOURCE_ENV_VAR, None)
    os.environ.pop(SCHEDULED_TASK_ID_ENV_VAR, None)

    # Keep the harness manager on its default /tmp/omnigent root.
    # Nesting harness UDS paths under caller-provided temp dirs can
    # exceed AF_UNIX path limits on macOS.
    pm = HarnessProcessManager()

    # MCP pool — the runner owns stdio MCP subprocess spawning.
    # The Omnigent server's POST /v1/sessions/{id}/mcp handles policy
    # evaluation and delegates execution here via
    # POST /v1/sessions/{id}/mcp/execute (tunneled through the WS
    # tunnel the runner opened to the Omnigent server at startup).
    # stdio_cwd=runner_workspace ensures relative command paths like
    # ".venv/bin/python" resolve against the user's project root.

    from omnigent.runner.mcp_manager import RunnerMcpManager

    # Reuse the caller's factory when given (shares one resolved SDK auth +
    # token cache); otherwise build our own.
    if auth_token_factory is None and not auth_resolved:
        auth_token_factory = _make_auth_token_factory()
    binding_token = _runner_tunnel_binding_token_from_env()

    def _server_client_factory() -> httpx.AsyncClient:
        return open_server_client(
            server_url,
            auth=_RunnerDatabricksAuth(auth_token_factory),
            # Announce the runner as a first-party non-browser client via the
            # sentinel Origin. The server's require_trusted_origin CSRF guard on
            # the multipart routes (POST /v1/sessions bundle create, file upload
            # — both reached from tool_dispatch over this client) requires a
            # trusted Origin; the runner sends none otherwise, so the sentinel is
            # what lets sys_session_create / sys_files_upload through. The factory
            # folds the routing/slice-key headers in on top; we pass only the
            # runner's tunnel-binding token (when present) alongside the Origin.
            headers={
                "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
                **(
                    {RUNNER_TUNNEL_TOKEN_HEADER: binding_token}
                    if binding_token is not None
                    else {}
                ),
            },
            timeout=httpx.Timeout(5.0, read=None),
            # NOTE: ``follow_redirects`` deliberately stays False.
            # ``_RunnerDatabricksAuth.auth_flow`` needs to *see* the
            # Databricks Apps OAuth login redirect (302 →
            # ``/oidc/...authorize``) to know it should re-mint the bearer
            # and retry the original POST. With ``follow_redirects=True``,
            # httpx walks the redirect chain inside the auth loop and
            # hands the auth flow only the terminal HTML login page,
            # defeating the retry. See ``_is_login_redirect_or_unauthorized``.
            follow_redirects=False,
        )

    server_client = _server_client_factory()
    # The runner already knows the host of its own session.
    remember_session_host(runner_primary_session_id(), os.environ.get(RUNNER_SLICE_KEY_ENV_VAR))

    mcp_manager = RunnerMcpManager(
        stdio_cwd=runner_workspace,
        server_client=server_client,
    )

    # Each resolution extracts into a fresh directory under this root; session
    # teardown removes a session's directories, and shutdown clears the rest.
    # A temporary root inside spec_resolver would break AgentSpec Path references.
    import tempfile

    _spec_cache = _AgentSpecCache(Path(tempfile.mkdtemp(prefix=f"runner-specs-{_runner_id}-")))
    _session_spec_workdirs = _SessionSpecWorkdirs()

    spec_resolver = _session_spec_resolver(server_client, _spec_cache, _session_spec_workdirs)

    host_owns_global_cleanup = _runner_host_owns_global_cleanup_from_env()

    # Out-of-process runner owns its own TerminalRegistry.
    from omnigent.inner.terminal import reap_orphaned_terminals
    from omnigent.terminals import TerminalRegistry
    from omnigent.terminals.pane_reaper import resolve_native_pane_idle_timeout_s

    _terminal_registry = TerminalRegistry(conversation_link_base_url=server_url)
    if not host_owns_global_cleanup:
        _reaped_terminals = reap_orphaned_terminals()
        if _reaped_terminals:
            _logger.info(
                "Reaped %d orphaned terminal tmux server(s) from prior runs",
                _reaped_terminals,
                extra={"session_id": runner_primary_session_id()},
            )

        try:
            from omnigent.native.native_bridge_common import reap_orphaned_native_bridge_dirs

            _reaped_bridge_dirs = reap_orphaned_native_bridge_dirs()
            if _reaped_bridge_dirs:
                _logger.info(
                    "Reaped %d orphaned native bridge dir(s) from prior runs",
                    _reaped_bridge_dirs,
                )
        except Exception:  # housekeeping must never block startup
            _logger.debug("native bridge-dir orphan sweep failed", exc_info=True)

    # Reuse the tunnel binding token for runner-side request auth.
    # The same secret is already shared between the
    # CLI launcher and this runner process via env var.
    runner_auth_token = binding_token

    app = create_runner_app(
        process_manager=pm,
        spec_resolver=spec_resolver,
        spec_workdir_cleanup=_session_spec_workdirs.release,
        spec_workdir_discard=_session_spec_workdirs.discard,
        server_client=server_client,
        mcp_reattach_client_factory=_server_client_factory,
        terminal_registry=_terminal_registry,
        runner_workspace=runner_workspace,
        per_session_workspace=isolate_session,
        mcp_manager=mcp_manager,
        auth_token=runner_auth_token,
        auth_token_factory=auth_token_factory,
        native_pane_idle_timeout_s=resolve_native_pane_idle_timeout_s(
            _load_runner_idle_timeout_s_from_config()
        ),
    )

    async def _start_pm() -> None:
        """Start harness process manager; register MCP prewarm metadata if requested."""
        await pm.start(sweep_orphans=not host_owns_global_cleanup)
        prewarm_path = os.environ.get(_RUNNER_PREWARM_SPEC_PATH_ENV_VAR)
        if prewarm_path and mcp_manager is not None:
            try:
                from omnigent.spec import load as _load_spec

                # The prewarm spec is a local operator-provided path
                # (set by the CLI local-runner spawn), so it is trusted
                # and ${VAR} expands against the operator env — unlike
                # tenant session-scoped bundles resolved from the server.
                prewarm_spec = _load_spec(Path(prewarm_path), expand_env=True)
                await mcp_manager.prewarm(prewarm_spec)
                _logger.info(
                    "runner MCP prewarm registered for %s (servers=%d)",
                    prewarm_path,
                    len(prewarm_spec.mcp_servers or []),
                    extra={"session_id": runner_primary_session_id()},
                )
            except Exception:
                _logger.exception(
                    "runner MCP prewarm failed for %s",
                    prewarm_path,
                    extra={"session_id": runner_primary_session_id()},
                )
        # Native-pane idle reaper (#1349): reclaims idle native CLI panes.
        _pane_reaper = getattr(app.state, "native_pane_reaper", None)
        if _pane_reaper is not None:
            await _pane_reaper.start()
        # Files staged for terminals: dead terminals' at start, then anything stale hourly.
        from omnigent.process_logging import data_dir
        from omnigent.terminals.file_staging import run_terminal_file_sweeper

        app.state.terminal_file_sweeper = asyncio.create_task(
            run_terminal_file_sweeper(_terminal_registry, data_dir=data_dir()),
            name="runner-terminal-file-sweeper",
        )
        if not host_owns_global_cleanup:
            from omnigent.harnesses.codex_native.process_registry import (
                reconcile_codex_native_process_registry,
            )
            from omnigent.harnesses.opencode_native.process_registry import (
                reconcile_opencode_native_process_registry,
            )

            with contextlib.suppress(Exception):
                await asyncio.to_thread(reconcile_codex_native_process_registry)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(reconcile_opencode_native_process_registry)
        # Liveness backstop for sub-agent dispatches wedged in ``launching``:
        # a child that never emits any edge would otherwise hold the parent's
        # work handle open forever with no error surfaced. The app's
        # wake-scheduling seam is passed so a reaped failure also wakes the
        # idle parent — the inbox insert alone would never be read.
        from omnigent.runner.subagent_work import run_subagent_launch_reaper

        app.state.subagent_launch_reaper = asyncio.create_task(
            run_subagent_launch_reaper(
                mark_terminal=app.state.mark_subagent_terminal_and_wake,
                reconcile_pending=app.state.reconcile_pending_subagent_results,
            ),
            name="runner-subagent-launch-reaper",
        )

    async def _stop_pm() -> None:
        """Stop runner-owned resources for graceful process exit.

        :returns: None.
        """
        await app.state.withdraw_session_compactions()
        _launch_reaper = getattr(app.state, "subagent_launch_reaper", None)
        if _launch_reaper is not None:
            _launch_reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _launch_reaper
        _file_sweeper = getattr(app.state, "terminal_file_sweeper", None)
        if _file_sweeper is not None:
            _file_sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _file_sweeper
        _pane_reaper = getattr(app.state, "native_pane_reaper", None)
        if _pane_reaper is not None:
            await _pane_reaper.shutdown()
        # Host shutdown skips per-session deletion, so close native servers here.
        from omnigent.runner.native import (
            teardown_all_codex_native_app_servers,
            teardown_all_opencode_native_servers,
        )

        with contextlib.suppress(Exception):
            await teardown_all_codex_native_app_servers()
        with contextlib.suppress(Exception):
            await teardown_all_opencode_native_servers()
        # The agent's host-Chrome tab watches hold DevTools connections.
        from omnigent.runner.chrome_browser_agent_watch import close_tab_watches

        with contextlib.suppress(Exception):
            await close_tab_watches()
        await pm.shutdown()
        await _terminal_registry.shutdown()
        if mcp_manager is not None:
            await mcp_manager.shutdown()
        await server_client.aclose()
        # A cancelled resolver can still own a worker; retire and clean under its lock.
        await asyncio.to_thread(_spec_cache.close)

    # starlette 1.x removed add_event_handler; drive startup/shutdown via lifespan.
    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        from omnigent.runner import pr_reports

        await _start_pm()
        reporter = pr_reports.PullRequestReporter(
            lambda *args, **kwargs: server_client.post(*args, **kwargs)
        )
        pr_reports.install(reporter)
        try:
            with monitor_event_loop(process_role="runner"):
                yield
        finally:
            pr_reports.install(None)
            await reporter.aclose()
            await _stop_pm()

    app.router.lifespan_context = _lifespan
    return app


def _handle_loop_exception(
    loop: asyncio.AbstractEventLoop,  # noqa: ARG001 — asyncio handler signature
    context: dict[str, object],
) -> None:
    """Attribute asynchronous failures without serializing callback arguments."""
    from websockets.exceptions import ConnectionClosedOK

    exc = context.get("exception")
    future = context.get("task") or context.get("future")
    handle = context.get("handle")
    callback = getattr(handle, "_callback", None)
    while isinstance(callback, functools.partial):
        callback = callback.func
    # Callback failures carry a Handle, but usually omit the receiver Future.
    callback_future = getattr(callback, "__self__", None)
    if future is None and isinstance(callback_future, asyncio.Future):
        future = callback_future
    coroutine = future.get_coro() if isinstance(future, asyncio.Task) else None
    extra = debug_event(
        "runner_async_failure",
        session_id=runner_primary_session_id(),
        exception_type=type(exc).__name__ if isinstance(exc, BaseException) else None,
        callback_name=getattr(callback, "__qualname__", None),
        coroutine_name=getattr(coroutine, "__qualname__", None),
        future_done=future.done() if isinstance(future, asyncio.Future) else None,
        future_cancelled=future.cancelled() if isinstance(future, asyncio.Future) else None,
        context_kind="callback"
        if handle is not None
        else "task"
        if isinstance(future, asyncio.Task)
        else "other",
    )
    if isinstance(exc, asyncio.CancelledError | ConnectionClosedOK):
        _logger.debug("asyncio teardown completed", exc_info=exc, extra=extra)
    elif isinstance(exc, BaseException):
        _logger.error("asyncio callback or task failed", exc_info=exc, extra=extra)
    else:
        _logger.error("asyncio reported an unhandled failure", extra=extra)


def _on_tunnel_reconnect(
    catch_up_scan: Callable[[], Awaitable[None]] | None,
) -> Callable[[], Awaitable[None]]:
    """Return the tunnel's reconnect callback: drop PR panel reads, then run *catch_up_scan*.

    While this runner was offline the host served the session's PR panel edits,
    which this process's cached reads predate.
    """

    async def reconnected() -> None:
        from omnigent.runner import pr_resource

        pr_resource.drop_panel_reads()
        if catch_up_scan is not None:
            await catch_up_scan()

    return reconnected


async def _run_tunnel_from_env() -> None:
    """Run the runner as a WebSocket tunnel client.

    :returns: None.
    """
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.runner.identity import get_stable_runner_id
    from omnigent.runner.transports.ws_tunnel.serve import serve_tunnel
    from omnigent.util.thread_pool_watchdog import watch_thread_pool

    # Bound the asyncio default executor before anything uses it (create_app,
    # telemetry, and every to_thread offload). Setting it here means Python's
    # lazy min(32, cpu+4)-thread default pool is never created.
    runner_executor = ThreadPoolExecutor(
        max_workers=_runner_threadpool_max_workers(),
        thread_name_prefix="runner",
    )
    asyncio.get_running_loop().set_default_executor(runner_executor)
    watch_thread_pool(runner_executor, thread_name_prefix="runner", process_role="runner")

    server_url = _server_url_from_env()
    auth_token_factory = _make_auth_token_factory()
    # Write the singleton to the canonical module so it is visible to all
    # importers even when this file runs as __main__ (which Python treats as a
    # separate module object from omnigent.runner._entry). Importing the
    # canonical name here ensures sys.modules registers it before any
    # harness code tries to read it.
    import omnigent.runner._entry as _canonical_entry

    _canonical_entry._set_runner_auth_factory(auth_token_factory)
    _set_runner_auth_factory(auth_token_factory)
    auth_token = auth_token_factory() if auth_token_factory is not None else None
    binding_token = _runner_tunnel_binding_token_from_env()
    parent_pid = _runner_parent_pid_from_env()
    runner_id = get_stable_runner_id()

    # Initialize OTel tracing in the runner process so the ExecutorAdapter
    # can emit spans for agent turns, tool calls, and LLM interactions.
    # No-op when OTEL_EXPORTER_OTLP_ENDPOINT is unset.
    try:
        from omnigent.runtime import telemetry

        telemetry.init("omni-runner")
    except Exception:  # best-effort; tracing failure must not crash the runner
        _logger.debug(
            "telemetry init failed in runner",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )

    # Reuse the tunnel's token factory for the app's httpx client so the
    # runner resolves Databricks auth once at boot, not twice.
    app = create_app(auth_token_factory=auth_token_factory, auth_resolved=True)
    from omnigent.native._native_forwarder_health import (
        last_post_at as native_forwarder_last_post_at,
    )
    from omnigent.runner.transports.ws_tunnel.event_delivery import RunnerEventDispatcher

    event_dispatcher = RunnerEventDispatcher()
    app.state.runner_event_dispatcher = event_dispatcher
    idle_timeout_s = _load_runner_idle_timeout_s_from_config()
    # starlette 1.x removed Router.startup/shutdown; drive the lifespan manually.
    _lifespan_cm = app.router.lifespan_context(app)
    await _lifespan_cm.__aenter__()
    # Move the now-static import graph out of GC's tracked set: cheaper cyclic
    # collections and fewer dirtied pages over the runner's life.
    gc.freeze()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    last_activity_at = loop.time()

    loop.set_exception_handler(_handle_loop_exception)

    def _mark_activity() -> None:
        """Record real runner work for the inactivity watchdog.

        Called by the WebSocket tunnel frame dispatcher for non-keepalive
        request frames.

        :returns: None.
        """
        nonlocal last_activity_at
        last_activity_at = loop.time()

    def _last_activity() -> float:
        """Return the last real runner activity time.

        Outbound native-forwarder event posts count too, so a mirrored
        sub-agent that is still streaming holds off the idle watchdog while
        the parent session is idle.

        :returns: Monotonic timestamp from the runner event loop.
        """
        return _runner_last_activity(
            last_activity_at,
            event_dispatcher.last_dispatch_at,
            native_forwarder_last_post_at(),
        )

    def _has_active_work() -> bool:
        """Return whether the runner is currently executing agent work.

        :returns: ``True`` while at least one agent turn is active.
        """
        callback = getattr(app.state, "has_active_work", None)
        return event_dispatcher.has_pending or (callable(callback) and bool(callback()))

    def _last_work_progress() -> float | None:
        """Return the newest work progress, independently of tunnel polling.

        Covers session events the app published (any turn, however short) and
        native forwarding (a mirrored sub-agent still streaming while its parent
        is idle). Request frames are left out: browsing a session is not work.

        :returns: Monotonic time of the newest progress, or ``None`` if none yet.
        """
        published = getattr(app.state, "last_event_published_at", None)
        published_at = published() if callable(published) else None
        stamps: list[float] = [
            stamp
            for stamp in (
                event_dispatcher.last_dispatch_at,
                native_forwarder_last_post_at(),
                published_at if isinstance(published_at, float) else None,
            )
            if stamp is not None
        ]
        return max(stamps, default=None)

    # Human-readable reason for why the runner is shutting down, recorded
    # by whichever path wins the shutdown race and logged on the way out so
    # the runner log explains the exit instead of just stopping.
    exit_reason: str | None = None

    def _record_exit_reason(reason: str) -> None:
        """Record the first observed shutdown reason.

        :param reason: Human-readable cause, e.g. ``"received SIGTERM"``.
        :returns: None.
        """
        nonlocal exit_reason
        if exit_reason is None:
            exit_reason = reason

    # Set when the launcher adopts this runner (tmux detach); makes the
    # parent-death killer stand down so the runner outlives the CLI.
    adopted_event = threading.Event()
    # Set when the host hangs up; the parent-death killer then lets work finish.
    finish_work_event = threading.Event()
    _shutting_down_state = getattr(app.state, "shutting_down", None)
    _install_signal_handlers(
        stop_event,
        adopted_event=adopted_event,
        finish_work_event=finish_work_event,
        record_reason=_record_exit_reason,
        mark_shutting_down=(
            _shutting_down_state.set if _shutting_down_state is not None else None
        ),
    )
    # Set (instead of stop_event) on an idle-reaper shutdown so the tunnel
    # drains its session streams and closes cleanly — the server then sees an
    # end-of-stream, not an abrupt drop that renders a scary error banner.
    tunnel_shutdown_event = asyncio.Event()
    # Loopback direct-attach listener: lets a browser on this machine attach
    # to terminals with zero relay legs. Best-effort — any failure keeps the
    # runner relay-only. Windows never runs the web terminal bridges, so the
    # listener is POSIX-only like the bridges themselves.
    direct_attach_listener = None
    direct_attach_token: str | None = None
    if sys.platform != "win32":
        try:
            from omnigent.runner.direct_attach import (
                allowed_origin_for_server,
                create_direct_attach_app,
                new_direct_attach_token,
                start_direct_attach_listener,
            )

            attach_handler = getattr(app.state, "terminal_attach_handler", None)
            allowed_origin = allowed_origin_for_server(server_url)
            if attach_handler is not None and allowed_origin is not None:
                direct_attach_token = new_direct_attach_token()
                direct_attach_listener = await start_direct_attach_listener(
                    create_direct_attach_app(
                        attach_handler,
                        token=direct_attach_token,
                        allowed_origins=frozenset({allowed_origin}),
                    )
                )
        except Exception:  # optimization only; never block the tunnel
            _logger.warning(
                "direct-attach listener setup failed",
                exc_info=True,
                extra={"session_id": runner_primary_session_id()},
            )
            direct_attach_listener = None

    def _has_sandbox_work() -> bool:
        """Return whether the runner is doing agent work, ignoring pane viewing.

        :returns: ``True`` while a turn, dispatch or native turn is active.
        """
        callback = getattr(app.state, "has_sandbox_work", None)
        if not callable(callback):
            return _has_active_work()
        return event_dispatcher.has_pending or bool(callback())

    # Each pong tells the server whether to keep a managed sandbox warm: while
    # the runner works, and for its idle timeout after (0: while connected), so
    # the sandbox lives as long as an idle runner would, but viewing alone does
    # not count.
    sandbox_busy = RunnerBusyCheck(_has_sandbox_work, _last_work_progress)
    keep_warm_grace_s = idle_timeout_s if idle_timeout_s > 0 else math.inf
    tunnel_task = asyncio.create_task(
        serve_tunnel(
            cast("_ASGIApp", app),  # FastAPI is ASGI-compatible; cast narrows for mypy
            server_url=server_url,
            runner_id=runner_id,
            runner_version=_RUNNER_VERSION,
            auth_token=auth_token,
            tunnel_token=binding_token,
            auth_token_factory=auth_token_factory,
            event_dispatcher=event_dispatcher,
            on_reconnect=_on_tunnel_reconnect(getattr(app.state, "catch_up_scan", None)),
            on_activity=_mark_activity,
            report_keep_warm=lambda: sandbox_busy.keep_warm(keep_warm_grace_s),
            shutdown_event=tunnel_shutdown_event,
            on_graceful_shutdown=getattr(app.state, "drain_session_streams", None),
            turn_in_flight=getattr(app.state, "turn_in_flight", None),
            direct_attach_port=(
                direct_attach_listener.port if direct_attach_listener is not None else None
            ),
            direct_attach_token=(
                direct_attach_token if direct_attach_listener is not None else None
            ),
        ),
        name=f"runner-ws-tunnel:{runner_id}",
    )
    stop_task = asyncio.create_task(stop_event.wait(), name="runner-signal-wait")
    idle_task: asyncio.Task[None] | None = None
    if idle_timeout_s > 0:

        def _request_idle_shutdown() -> None:
            """Attribute the exit to the idle watchdog, then drain gracefully.

            Signals the tunnel (not stop_event) so it flushes each session
            stream's ``[DONE]`` and completes its close handshake before the
            process exits; the tunnel task then returns on its own and the main
            wait below unwinds. Does NOT set stop_event — that would trip the
            abrupt-teardown path (cancel the tunnel mid-drain).

            :returns: None.
            """
            _record_exit_reason("idle timeout reached")
            tunnel_shutdown_event.set()

        idle_task = asyncio.create_task(
            _run_inactivity_monitor(
                idle_timeout_s=idle_timeout_s,
                get_last_activity=_last_activity,
                has_active_work=_has_active_work,
                request_shutdown=_request_idle_shutdown,
            ),
            name=f"runner-idle-monitor:{runner_id}",
        )
    if parent_pid is not None:

        def _request_parent_death_shutdown() -> None:
            """Attribute the exit to parent death, then stop on the loop.

            Invoked from the parent-death daemon thread, so the reason is
            recorded and the stop event set via the event loop.

            :returns: None.
            """
            _record_exit_reason("parent process died")
            loop.call_soon_threadsafe(stop_event.set)

        def _request_finished_work_shutdown() -> None:
            """Close the tunnel as idle once a hung-up host's work finished.

            :returns: None.
            """
            _record_exit_reason("parent process hung up; in-flight work finished")
            loop.call_soon_threadsafe(tunnel_shutdown_event.set)

        # Orphan guard runs on a dedicated daemon thread, not the event
        # loop: if the loop wedges during shutdown (harness mid-boot when
        # the host dies), an event-loop watchdog could never fire. The
        # thread requests graceful shutdown via the loop, then hard-exits
        # as a backstop. See _run_parent_death_killer.
        threading.Thread(
            target=_run_parent_death_killer,
            args=(parent_pid, _request_parent_death_shutdown),
            kwargs={
                "adopted": adopted_event,
                "finish_work": finish_work_event,
                "has_active_work": _has_active_work,
                "request_idle_shutdown": _request_finished_work_shutdown,
            },
            name=f"runner-parent-killer:{parent_pid}",
            daemon=True,
        ).start()
    wait_tasks = {tunnel_task, stop_task}
    if idle_task is not None:
        wait_tasks.add(idle_task)
    try:
        done, _ = await asyncio.wait(
            wait_tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if tunnel_task in done:
            # The tunnel returning first means the WS connection ended on its
            # own rather than a signal/idle/parent-death shutdown request.
            _record_exit_reason("websocket tunnel closed")
            await tunnel_task
        elif idle_task is not None and idle_task in done and tunnel_shutdown_event.is_set():
            # Idle reaper fired: it signalled the tunnel to drain its session
            # streams and close cleanly, then the monitor returned (so idle_task
            # is done). Wait for the tunnel to finish that graceful close —
            # bounded — instead of falling straight into the finally, which
            # would cancel it mid-drain and turn the clean end-of-stream back
            # into an abrupt drop. A tunnel that overruns the budget is
            # cancelled by the finally as a backstop.
            await asyncio.wait({tunnel_task}, timeout=_GRACEFUL_SHUTDOWN_TUNNEL_TIMEOUT_S)
    finally:
        # Log why the runner is stopping so the runner log explains the exit.
        # A crash unwinding through here is attributed by sys.excepthook with
        # its traceback, so only record the reason for an orderly shutdown.
        if sys.exc_info()[0] is None:
            _logger.info(
                "runner exiting: %s",
                exit_reason or "shutdown requested",
                extra={"session_id": runner_primary_session_id()},
            )
        for task in wait_tasks:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task
        with contextlib.suppress(asyncio.CancelledError):
            await tunnel_task
        if idle_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await idle_task
        if direct_attach_listener is not None:
            with contextlib.suppress(Exception):
                await direct_attach_listener.stop()
        await _lifespan_cm.__aexit__(None, None, None)


def _install_signal_handlers(
    stop_event: asyncio.Event,
    adopted_event: threading.Event | None = None,
    record_reason: Callable[[str], None] | None = None,
    mark_shutting_down: Callable[[], None] | None = None,
    finish_work_event: threading.Event | None = None,
) -> None:
    """Install process signal handlers that request graceful shutdown.

    :param stop_event: Event set when SIGINT or SIGTERM arrives.
    :param adopted_event: Optional event set when
        :data:`RUNNER_ADOPT_SIGNAL` arrives, telling the parent-death
        killer to stand down so the runner survives an intentional CLI
        exit (tmux detach). ``None`` skips the handler.
    :param record_reason: Optional callback given the signal name when a
        shutdown signal arrives, so the exit log line can attribute the
        cause. ``None`` skips attribution.
    :param mark_shutting_down: Optional callback invoked (no args) when a
        shutdown signal arrives, before any teardown runs — lets app.py tell
        an intentional stop from a real crash when a terminal watcher races
        the shutdown. ``None`` skips it.
    :param finish_work_event: Optional event set when
        :data:`RUNNER_FINISH_WORK_SIGNAL` arrives (the host requested it on SIGHUP).
        ``None`` skips the handler.
    :returns: None.
    """
    loop = asyncio.get_running_loop()

    def _handle_shutdown_signal(sig: int) -> None:
        """Record the triggering signal and request graceful shutdown.

        :param sig: The delivered signal number, e.g. ``signal.SIGTERM``.
        :returns: None.
        """
        if record_reason is not None:
            record_reason(f"received {signal.Signals(sig).name}")
        if mark_shutting_down is not None:
            mark_shutting_down()
        stop_event.set()

    degraded = False

    def _try_add_handler(sig: int, callback: Callable[..., None], *args: object) -> None:
        """Register one handler; degrade instead of crashing the runner.

        ``add_signal_handler`` raises RuntimeError when the loop's signal
        wakeup fd is unusable — observed in zygote-forked runners whose
        wakeup fd ended up in blocking mode ("the fd N must be in
        non-blocking mode"), crash-looping every fork of the session.
        Graceful-shutdown handlers are a nicety: a runner without them
        still serves sessions and still exits via the parent-death
        backstop, so warn once and continue instead of dying.

        :param sig: Signal number to register.
        :param callback: Handler invoked when the signal arrives.
        :param args: Positional arguments passed to ``callback``.
        :returns: None.
        """
        nonlocal degraded
        if degraded:
            return
        try:
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, callback, *args)
        except RuntimeError:
            degraded = True
            _logger.warning(
                "Signal handler registration failed; continuing without "
                "graceful-shutdown signal handling",
                exc_info=True,
                extra={"session_id": runner_primary_session_id()},
            )

    for sig in (signal.SIGINT, signal.SIGTERM):
        _try_add_handler(sig, _handle_shutdown_signal, sig)
    from omnigent.runner.identity import RUNNER_ADOPT_SIGNAL, RUNNER_FINISH_WORK_SIGNAL

    if adopted_event is not None and RUNNER_ADOPT_SIGNAL is not None:
        _try_add_handler(RUNNER_ADOPT_SIGNAL, adopted_event.set)
    if finish_work_event is not None and RUNNER_FINISH_WORK_SIGNAL is not None:
        _try_add_handler(RUNNER_FINISH_WORK_SIGNAL, finish_work_event.set)
        # A degraded loop or one lacking signal support can leave inherited
        # SIG_IGN, which survives exec and leaks into exec'd agents; replace it
        # with a plain handler that records the hangup and resets on exec.
        if degraded or signal.getsignal(RUNNER_FINISH_WORK_SIGNAL) is signal.SIG_IGN:

            def _record_finish_work(_signum: int, _frame: FrameType | None) -> None:
                finish_work_event.set()

            with contextlib.suppress(ValueError, OSError):
                signal.signal(RUNNER_FINISH_WORK_SIGNAL, _record_finish_work)


def _install_crash_logging() -> None:
    """Log the exit reason for otherwise-silent runner crashes.

    Chains a ``sys.excepthook`` that records any uncaught exception (the
    "randomly dying" case) to the runner log before the interpreter
    prints its traceback and exits. Signals, idle timeout, and tunnel
    drops are attributed at their own sites; this covers the crashes that
    would otherwise leave only a bare traceback on stderr.

    Note: neither this hook nor ``atexit`` fires on ``os._exit`` (the
    parent-death backstop, which logs its own reason) or on ``SIGKILL``.
    Idempotent: a second call is a no-op so repeated installs never stack.

    :returns: None.
    """
    previous_hook = sys.excepthook
    if getattr(previous_hook, "_omnigent_runner_crash_hook", False):
        return

    def _log_uncaught(
        exc_type: type[BaseException],
        exc: BaseException,
        traceback: TracebackType | None,
    ) -> None:
        """Record an uncaught exception, then defer to the prior hook.

        :param exc_type: The exception class, e.g. ``RuntimeError``.
        :param exc: The exception instance.
        :param traceback: The associated traceback object.
        :returns: None.
        """
        with contextlib.suppress(Exception):
            _logger.critical(
                "runner exiting: uncaught %s: %s",
                exc_type.__name__,
                exc,
                exc_info=(exc_type, exc, traceback),
                extra={"session_id": runner_primary_session_id()},
            )
        previous_hook(exc_type, exc, traceback)

    _log_uncaught._omnigent_runner_crash_hook = True  # type: ignore[attr-defined]
    sys.excepthook = _log_uncaught


def _maybe_prewarm_ambient_detection() -> None:
    """Prewarm ambient provider detection for claude-native launches.

    Terminal auto-create resolves the session's provider config, and on a
    machine with no explicit provider that runs ambient detection — on macOS
    a ``claude auth status`` subprocess (~0.6-0.9s) — inside the
    user-visible "Starting up…" window. Starting the sweep at boot overlaps
    it with tunnel connect and session init instead.

    Gated on the launch-harness stamp the host injects (absent for CLI-local
    runners and hosts that predate it), so other harnesses don't pay a
    speculative subprocess on every launch.
    """
    from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT
    from omnigent.runner.identity import RUNNER_LAUNCH_HARNESS_ENV_VAR

    if os.environ.get(RUNNER_LAUNCH_HARNESS_ENV_VAR) != CLAUDE_NATIVE_CODING_AGENT.harness:
        return
    from omnigent.onboarding.ambient import prewarm_detect_providers

    prewarm_detect_providers()


def _ignore_finish_work_signal_until_handled() -> None:
    """Ignore the finish-work signal until the loop handler is installed.

    The host may send the finish-work signal while a runner is still booting,
    before :func:`_install_signal_handlers` runs. Its default action would
    terminate the runner abruptly, so ignore it during boot; the loop handler
    later swaps in finish-work handling.
    """
    from omnigent.runner.identity import RUNNER_FINISH_WORK_SIGNAL

    if RUNNER_FINISH_WORK_SIGNAL is None:
        return
    with contextlib.suppress(ValueError, OSError):
        signal.signal(RUNNER_FINISH_WORK_SIGNAL, signal.SIG_IGN)


def main() -> None:
    """Console entry point for the runner tunnel process.

    :returns: None.
    """
    # Set the boot-time disposition before the slow imports below, so an early
    # hangup cannot kill the runner while they run.
    _ignore_finish_work_signal_until_handled()
    from omnigent.process_logging import configure_process_logging
    from omnigent.telemetry.request_headers import set_client_component

    set_client_component("runner")

    configure_process_logging("runner", force=True)
    _install_crash_logging()
    _maybe_prewarm_ambient_detection()
    try:
        asyncio.run(_run_tunnel_from_env())
    except RuntimeError as exc:
        if not str(exc).startswith(
            (RUNNER_TUNNEL_REJECTION_PREFIX, RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX)
        ):
            raise
        # A fatal tunnel auth failure is an expected, actionable exit — log the
        # reason but keep stderr to the concise message (no traceback).
        _logger.error("runner exiting: %s", exc, extra={"session_id": runner_primary_session_id()})
        print(f"error: {exc}", file=sys.stderr)
        # A refused credential gets its own code so the host reports a sign-in problem.
        auth_rejected = isinstance(exc, RunnerTunnelAuthRejectedError)
        raise SystemExit(RUNNER_AUTH_REJECTED_EXIT_CODE if auth_rejected else 1) from None


if __name__ == "__main__":
    main()
