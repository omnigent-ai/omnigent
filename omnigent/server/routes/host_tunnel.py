"""Server-side WebSocket endpoint for host tunnels.

Hosts (machines running ``omnigent host``) connect here via
outbound WebSocket. The server sends control frames
(launch/stop runner) over the tunnel; the host process spawns
or terminates runner subprocesses accordingly.

The host sends a ``host.hello`` frame on connect advertising its
version, name, live runner IDs, and harness readiness, then reports
readiness changes while connected. The server validates
``frame_protocol_version`` for version-skew enforcement (strict-major).

The endpoint registers the host in the :class:`HostRegistry`
(in-memory, per-replica) and upserts the host in the ``hosts``
DB table (cross-replica, persistent).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from omnigent.db.db_models import InvalidUuidError, uuid_to_bytes
from omnigent.db.utils import now_epoch
from omnigent.debug_logging import debug_event, set_current_user_id
from omnigent.errors import ErrorCategory, ErrorImpact, ErrorPhase
from omnigent.host.frames import (
    CAP_CHROME_COPY_SIGN_INS,
    CAP_CHROME_PROFILE_SETUP,
    CAP_CHROME_PROFILE_SETUP_CONFIG,
    CAP_HARNESS_ACCOUNTS,
    IMPORT_SESSION_MAX_CONNECTION_REASSEMBLED_CHARS,
    SERVER_CAPABILITIES,
    SERVER_CAPABILITIES_HEADER,
    HostChromeBrowserConfigResultFrame,
    HostChromeCopySignInsResultFrame,
    HostChromeProfileResetResultFrame,
    HostChromeProfileSetupCancelResultFrame,
    HostChromeProfileSetupCompletedFrame,
    HostChromeProfileSetupConfigResultFrame,
    HostChromeProfileSetupResultFrame,
    HostChromeProfileSetupSettingsFrame,
    HostChromeProfileSetupStatusResultFrame,
    HostCloneRepositoryResultFrame,
    HostConnectionErrorFrame,
    HostCreateDirResultFrame,
    HostCreateWorktreeResultFrame,
    HostDetectCredentialsResultFrame,
    HostDiskStatusFrame,
    HostFsResultFrame,
    HostHarnessLoginCancelResultFrame,
    HostHarnessLoginCompletedFrame,
    HostHarnessLoginResultFrame,
    HostHarnessLogoutResultFrame,
    HostHarnessReadinessFrame,
    HostHarnessStartupResultFrame,
    HostHelloFrame,
    HostImportedLocalSession,
    HostImportLocalDoneFrame,
    HostImportLocalProgressFrame,
    HostImportLocalProgressStopFrame,
    HostImportLocalSessionChunkFrame,
    HostImportLocalSessionFrame,
    HostInstallHarnessResultFrame,
    HostLaunchRunnerResultFrame,
    HostListDirResultFrame,
    HostListWorktreesResultFrame,
    HostMcpServersResultFrame,
    HostMcpToolsResultFrame,
    HostModelOptionsResultFrame,
    HostPluginsResultFrame,
    HostProbeAccountsResultFrame,
    HostRecoverSessionsFrame,
    HostRefreshHarnessesResultFrame,
    HostRemoveWorktreeResultFrame,
    HostRunnerExitedFrame,
    HostRunnerStatusResultFrame,
    HostSetMcpServerEnabledResultFrame,
    HostSkillContentResultFrame,
    HostSkillsResultFrame,
    HostStatResultFrame,
    HostStopRunnerResultFrame,
    HostStoreSecretResultFrame,
    HostWorkspaceReplyFrame,
    ImportLocalSessionChunkAssembler,
    decode_host_frame,
    decode_imported_local_session_json,
    encode_host_frame,
)
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.runner.transports.ws_tunnel.diagnostics import silence_source
from omnigent.runner.transports.ws_tunnel.frames import (
    PingFrame,
    PongFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import tenant_scope_workspace_id
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import (
    CHROME_BROWSER_PROFILE_SETUP_GATE,
    DeploymentGate,
    HarnessInstallGate,
    deployment_gate_enabled,
    harness_install_enabled,
    import_progress_enabled,
)
from omnigent.server.host_registry import (
    HostConnection,
    HostRegistry,
    RunnerExitReports,
    deliver_workspace_reply,
    update_harness_accounts,
)
from omnigent.server.routes._host_launch import resolve_host_liveness_window_s
from omnigent.server.tunnel_handshake import receive_tunnel_hello
from omnigent.stores.host_store import HOST_LIVENESS_TTL_S, HostNameConflictError, HostStore

if TYPE_CHECKING:
    from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup
    from omnigent.server.managed_hosts import ManagedSandboxDeployment

_logger = logging.getLogger(__name__)

SUPPORTED_FRAME_PROTOCOL_MAJOR = 1
PING_INTERVAL_S = 30.0
PING_MISS_THRESHOLD = 3


def host_ping_interval_s(app_state: object) -> float:
    """The host tunnel's ping cadence, from the optional ``host_ping_interval_s`` hook.

    A deployment may set ``app.state.host_ping_interval_s`` to a callable returning
    seconds. It is called from the event loop before every ping to every host, so it
    must be cheap and must not block. A change applies without a restart. A hook that
    raises, or returns a value that is not positive or whose ``PING_MISS_THRESHOLD``
    multiple is not finite, falls back to ``PING_INTERVAL_S``: a zero or negative
    interval would close healthy tunnels, an infinite or NaN one would stop the ping
    timeout, and one too large would overflow its sum. A host is declared dead once it
    has answered none of its last ``PING_MISS_THRESHOLD`` pings, so the ping timeout and
    the duplicate-host check allow the sum of those pings' intervals: at a steady
    cadence that is ``PING_MISS_THRESHOLD`` intervals, and a change phases in over that
    many pings. When the interval is longer than the heartbeat writer's gap
    (:func:`host_heartbeat_max_gap_s`), the durable heartbeat also persists on its own,
    so a connected host's row stays younger than ``HOST_LIVENESS_TTL_S`` at any cadence
    and every liveness check keeps reading the host as live. The managed-host wake and
    an import's silent-host check wait out the connection's ping gap
    (``HostConnection.ping_gap_s``), so they follow a change when the pings do. A
    shorter interval adds no database writes: the writer still persists at most once per
    ``PING_INTERVAL_S`` (:class:`_HeartbeatWriteCap`).

    :param app_state: The app's ``state``, e.g. ``ws.app.state``.
    :returns: The interval in seconds, e.g. ``30.0``.
    """
    interval_fn = getattr(app_state, "host_ping_interval_s", None)
    if interval_fn is None:
        return PING_INTERVAL_S
    try:
        interval_s = float(interval_fn())
    except Exception:  # A deployment hook must not stop the ping loop.
        _logger.warning("host_ping_interval_s raised; using the default", exc_info=True)
        return PING_INTERVAL_S
    # The ping timeout sums PING_MISS_THRESHOLD intervals, so that sum must be finite too.
    if not math.isfinite(interval_s * PING_MISS_THRESHOLD) or interval_s <= 0:
        _logger.warning("host_ping_interval_s returned %r; using the default", interval_s)
        return PING_INTERVAL_S
    return interval_s


def host_liveness_window_s(app_state: object) -> int:
    """The host-liveness window, from the optional ``host_liveness_ttl_s`` hook.

    The same window the host list and the offline check apply
    (``create_app(host_liveness_ttl_s=...)``), read live through the same
    validation (:func:`~omnigent.server.routes._host_launch.resolve_host_liveness_window_s`):
    a hook that raises, or returns a value that is not positive after ``int()``,
    falls back to ``HOST_LIVENESS_TTL_S``, so a bad hook can't stop the heartbeat
    writer.

    :param app_state: The app's ``state``, e.g. ``ws.app.state``.
    :returns: The window in seconds, e.g. ``90``.
    """
    ttl_s = resolve_host_liveness_window_s(getattr(app_state, "host_liveness_ttl_s", None))
    return HOST_LIVENESS_TTL_S if ttl_s is None else ttl_s


def host_heartbeat_max_gap_s(app_state: object, ping_interval_s: float) -> float | None:
    """How long the heartbeat writer may wait for a ping before persisting on its own.

    Each ping requests a heartbeat. The gap is half the configured liveness window
    (:func:`host_liveness_window_s`), capped at ``HOST_LIVENESS_TTL_S`` minus one
    default ping interval. The configured window covers only the routes that take
    it; every other liveness check, managed-host recovery included, keeps the fixed
    ``HOST_LIVENESS_TTL_S``. The cap keeps a connected host's row younger than that
    fixed window, with one default interval left for the write itself, however wide
    the configured window is. When pings are further apart than the gap, the writer
    also persists once the gap passes without a request. Otherwise every ping comes
    first and the writer waits for it, so writes stay one per ping, or one per
    ``PING_INTERVAL_S`` when pings are closer together (:class:`_HeartbeatWriteCap`).
    That cap also holds the writes the gap triggers, so a row can go up to
    ``PING_INTERVAL_S`` unwritten. A configured window shorter than twice that
    can't be kept within half the window, and one no longer than it reads a
    connected host as offline between writes; configure at least twice the interval.

    :param app_state: The app's ``state``, e.g. ``ws.app.state``.
    :param ping_interval_s: The cadence the ping loop is using, e.g. ``30.0``.
    :returns: The gap in seconds when the ping cadence is longer than it, e.g.
        ``45.0`` for 120 s pings with the default window, else ``None``.
    """
    gap_s = min(host_liveness_window_s(app_state) / 2, HOST_LIVENESS_TTL_S - PING_INTERVAL_S)
    return gap_s if ping_interval_s > gap_s else None


_HEARTBEAT_FAILURE_LOG_INTERVAL_S = 60.0
# How far ahead of its slot a heartbeat write may start, as a share of
# PING_INTERVAL_S: 5 s at the default 30 s, so a ping that comes a little early
# still writes at once.
_HEARTBEAT_WRITE_EARLY_SHARE = 1 / 6


class _HeartbeatWriteCap:
    """Hold a connection's heartbeat writes to one per ``PING_INTERVAL_S``.

    Each write books the next slot one ``PING_INTERVAL_S`` after its own slot, or
    after its start when it ran late. A write may start up to
    ``_HEARTBEAT_WRITE_EARLY_SHARE`` of the interval before its slot, so pings that
    arrive alternately a little early and a little late each write as they come.
    A request that comes earlier waits for that point, and requests made while it
    waits share its write. At the default 30 s, writes are therefore at least 25 s
    apart, any n intervals hold at most n + 1 of them, and the long-run rate is at
    most one per interval. No request is dropped: a held write runs within one
    interval of the previous write's start. A write that starts late, because the
    one before it was still running, moves the slots with it: later pings at the
    same cadence may then each wait, up to the interval less the early share, but
    still write once each.

    ``PING_INTERVAL_S`` is read on each call. Times come from the event loop's
    clock, the one ``asyncio.sleep`` uses.
    """

    def __init__(self) -> None:
        """Start with no write booked, so the first write runs at once."""
        self._next_slot: float | None = None

    def hold_s(self, now: float) -> float:
        """How long a write requested at ``now`` must wait.

        :param now: The event loop's time, e.g. ``1000.0``.
        :returns: Seconds to wait, e.g. ``0.0`` when the write may run now.
        """
        if self._next_slot is None:
            return 0.0
        early_s = PING_INTERVAL_S * _HEARTBEAT_WRITE_EARLY_SHARE
        return max(0.0, self._next_slot - early_s - now)

    def book(self, started_at: float) -> None:
        """Book the slot of a write starting now.

        :param started_at: The event loop's time as the write starts, e.g.
            ``1029.5``.
        """
        slot = started_at if self._next_slot is None else max(self._next_slot, started_at)
        self._next_slot = slot + PING_INTERVAL_S


# Per phase: persistence/workers, diagnostics and notification total at most 15s.
_DISCONNECT_CLEANUP_TIMEOUT_S = 5.0
_HARNESS_ACCOUNT_PROBE_TIMEOUT_S = 30.0
# WebSocket close codes a host sends on purpose: 1000 normal, 1001 going away.
_CLEAN_CLOSE_CODES = frozenset({1000, 1001})

RunnerExitedCallback = Callable[[str, str, str], Awaitable[None]]
"""Async ``(host_id, runner_id, error)`` hook for a ``host.runner_exited`` report."""


def log_runner_exited(
    host_id: str,
    runner_id: str,
    error: str,
    *,
    session_id: str | None = None,
) -> None:
    """Emit the ``runner_exited`` debug event for a host-reported runner death.

    Callers that can resolve the runner's bound sessions emit one row per
    session so each crash row is attributable; ``session_id=None`` is the
    fallback when no session is bound or the lookup is unavailable.

    :param host_id: Reporting host, e.g. ``"host_abc"``.
    :param runner_id: The dead runner, e.g. ``"runner_abc123..."``.
    :param error: Daemon-composed cause (exit code + log tail).
    :param session_id: Session bound to the runner, if known.
    :returns: None.
    """
    # A runner-process fault; the free-text cause is unparsed, and the runner
    # may have died before or during a turn, so the lifecycle stage is unknown.
    _logger.warning(
        "Host %s reported runner %s exited: %s",
        host_id,
        runner_id,
        error,
        extra=debug_event(
            "runner_exited",
            session_id=session_id,
            host_id=host_id,
            runner_id=runner_id,
            error_category=ErrorCategory.RUNNER.value,
            error_impact=ErrorImpact.BLOCKING.value,
            error_phase=ErrorPhase.UNKNOWN.value,
        ),
    )


def create_host_tunnel_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    *,
    auth_provider: AuthProvider | None = None,
    on_host_connect: Callable[[str, str | None], Awaitable[None]] | None = None,
    on_host_disconnect: Callable[[str, str | None], Awaitable[None]] | None = None,
    on_host_update: Callable[[str, str | None], Awaitable[None]] | None = None,
    on_runner_exited: RunnerExitedCallback | None = None,
    on_session_recovery: Callable[[HostConnection, list[str]], Coroutine[Any, Any, None]]
    | None = None,
    local_single_user: bool | None = None,
    runner_exit_reports: RunnerExitReports | None = None,
    harness_install: HarnessInstallGate = False,
    sandbox_config: ManagedSandboxDeployment | None = None,
    chrome_profile_setup: ChromeBrowserProfileSetup | None = None,
    chrome_browser_profile_setup_enabled: DeploymentGate = True,
) -> APIRouter:
    """Build the router hosting the ``/hosts/{id}/tunnel`` WS endpoint.

    Mounted with ``prefix="/v1"`` so the final path is
    ``/v1/hosts/{host_id}/tunnel``.

    :param host_registry: In-memory registry of live host
        connections on this replica.
    :param host_store: Persistent store for host registrations
        (cross-replica). Also the credential source for SERVER-MANAGED
        sandbox hosts: a connection presenting the managed-host token
        header authenticates via
        :meth:`HostStore.resolve_launch_token` instead of
        *auth_provider* (sandboxes have no user credentials).
    :param auth_provider: Optional auth provider for user identity.
        When set, the authenticated user is recorded as the host
        owner.
    :param on_host_connect: Optional async callback fired after a
        host's tunnel is established. Receives the ``host_id``.
        Used for reconnect reconciliation.
    :param on_runner_exited: Optional async callback fired when a host
        reports one of its spawned runners died unexpectedly
        (``host.runner_exited``). Receives ``(host_id, runner_id, error)``.
        The server wires this to mark the runner's session(s) failed
        and push the cause to the open view — the only failure signal
        for a runner that crashed before connecting its tunnel (so the
        runner-tunnel ``on_runner_disconnect`` path never fires). When
        set, it owns the ``runner_exited`` event (see
        :func:`log_runner_exited`) so rows carry the bound session.
    :param on_host_disconnect: Optional async callback fired when
        a host's tunnel closes. Receives the ``host_id``.
    :param on_host_update: Optional async callback fired when a connected
        host reports changed harness readiness. Receives ``host_id`` and owner.
    :param local_single_user: When ``True``, allow a host to re-own a
        ``host_id`` already registered under a different owner — needed
        only for the single-user loopback local server, where the owner
        legitimately changes across an accounts↔header auth-mode flip.
        ``None`` (the default) resolves from ``OMNIGENT_LOCAL_SINGLE_USER``
        so the deployed multi-user server (which never sets it) keeps the
        W2-class host-hijack boundary. Tests pass an explicit bool.
    :param runner_exit_reports: Shared store for ``host.runner_exited``
        reports, read by the runner status endpoint. ``None`` (e.g.
        minimal test wiring) drops the reports.
    :param harness_install: Static or callable harness-install gate. A capable
        host is asked for accounts after connect only when this resolves true.
    :param sandbox_config: Provider TTLs for renewing authenticated managed
        hosts. Missing providers keep their existing token expiry.
    :param chrome_profile_setup: The Chrome browser profile setup sent once on
        connect to hosts advertising ``CAP_CHROME_PROFILE_SETUP``. ``None``
        sends nothing, so hosts fall back to their own environment.
    :param chrome_browser_profile_setup_enabled: Static or callable deployment gate.
        A callable runs in a worker thread in each connection's request scope after
        the capability checks and before registration. See
        :func:`omnigent.server.app.create_app` for the callable contract.
    :returns: A FastAPI router with the host tunnel endpoint.
    """
    from omnigent.server.auth import local_single_user_enabled

    allow_host_id_reown = (
        local_single_user if local_single_user is not None else local_single_user_enabled()
    )
    router = APIRouter()

    @router.websocket("/hosts/{host_id}/tunnel")
    async def tunnel(ws: WebSocket, host_id: str) -> None:
        """Accept a host's outbound WebSocket tunnel.

        Protocol:
        1. Authenticate the owner from the handshake (BEFORE accept).
        2. Accept the WS upgrade.
        3. Receive the ``host.hello`` frame.
        4. Validate ``frame_protocol_version`` (strict-major).
        5. Refuse an older host while a newer one is live on the same id.
        6. Upsert in the ``hosts`` DB table.
        7. Register in the :class:`HostRegistry`.
        8. Start sender, receiver, and ping loops.
        9. On disconnect: deregister, set offline in DB.
        """
        # Legacy hosts dial in with ``host_<hex>`` — normalise to the stored
        # bare form. Malformed ids are refused here because WebSocket routes
        # bypass the app's StatementError→404 handler.
        try:
            host_id = uuid_to_bytes(host_id).hex()
        except InvalidUuidError:
            _logger.warning("Refusing host tunnel: malformed host id %r", host_id)
            # Refuse with a real HTTP 400 + body rather than a bare pre-accept
            # close: the latter reaches the client as an opaque 403 (empty
            # body), indistinguishable from an auth failure. A 400 that names
            # the problem lets the host surface an actionable error.
            await _refuse_upgrade(
                ws,
                status=400,
                reason=(
                    f"Invalid host id {host_id!r}: host ids must be UUIDs. Set "
                    "OMNIGENT_HOST_ID to a UUID (or unset it to have one "
                    "generated) and reconnect."
                ),
            )
            return

        # Authenticate from the handshake BEFORE accepting the upgrade,
        # so an unauthenticated peer never completes the WS handshake — no
        # acceptance oracle and no pre-auth protocol I/O. ``get_user_id`` reads
        # only the handshake headers/cookies, which Starlette exposes before
        # ``accept()``.
        managed_token = ws.headers.get(MANAGED_HOST_TOKEN_HEADER)
        managed_token_ttl_s = None
        if managed_token is not None:
            # A managed-host launch token is an explicit credential: when
            # presented, it must resolve — never fall through to user auth
            # (a peer that chose this header has no user identity to fall
            # back on, and falling back would let a junk token downgrade
            # into header/anonymous auth). The token is resolved against
            # THIS path's host_id, so presenting it for any other path
            # fails closed — a leaked token cannot register arbitrary hosts.
            managed = await asyncio.to_thread(
                host_store.resolve_launch_token, host_id, managed_token
            )
            if managed is None:
                await ws.close(code=4004, reason="unauthenticated")
                return
            tunnel_owner = managed.user_id
            if sandbox_config is not None:
                provider_config = sandbox_config.for_provider(managed.sandbox_provider)
                if (
                    provider_config is None
                    and len(sandbox_config.configs) == 1
                    and sandbox_config.default.provider is None
                ):
                    try:
                        launcher = await asyncio.to_thread(sandbox_config.default.launcher_factory)
                    except Exception:
                        _logger.debug(
                            "Cannot resolve sandbox provider for host %s; skipping token renewal",
                            host_id,
                            exc_info=True,
                        )
                    else:
                        if launcher.provider == managed.sandbox_provider:
                            provider_config = sandbox_config.default
                if provider_config is not None:
                    managed_token_ttl_s = provider_config.token_ttl_s
        elif auth_provider is not None:
            authenticated_owner = auth_provider.get_user_id(ws)
            if authenticated_owner is None:
                # Auth is enabled but this peer didn't authenticate. Fail
                # closed — never fall back to RESERVED_USER_LOCAL, which is
                # admin-equivalent under the multi-user header scheme
                # Closing before accept() refuses the handshake.
                await ws.close(code=4004, reason="unauthenticated")
                return
            tunnel_owner = authenticated_owner
        else:
            # No auth provider configured = explicit single-user / local
            # deployment; RESERVED_USER_LOCAL is the accepted local owner
            # (consistent with get_user_id returning None on the HTTP side).
            tunnel_owner = RESERVED_USER_LOCAL

        # Attribute debug-log records emitted while servicing this host's tunnel
        # to its owner. This WebSocket handler runs in its own task, so the set
        # is scoped to this connection (child loop tasks inherit it) and cannot
        # bleed across concurrent host connections.
        set_current_user_id(tunnel_owner)

        # Reject a cross-owner takeover before accept(). ``host_id`` is
        # UNIQUE, so a peer authenticated as one user dialing in on a
        # host_id owned by another collides inside ``upsert_on_connect`` —
        # but only AFTER accept(), as an opaque IntegrityError that drops
        # the tunnel post-handshake while the host keeps printing
        # "✓ Connected" and reconnect-loops. Catching it here makes the
        # refusal clean and fatal. Skipped for the single-user local server
        # (allow_host_id_reown re-owns in place); the IntegrityError stays
        # the backstop for the connect/connect race this can't lock.
        if not allow_host_id_reown:
            existing = await asyncio.to_thread(host_store.get_host, host_id)
            if existing is not None and existing.user_id != tunnel_owner:
                _logger.warning(
                    "Refusing host %s: registered to owner %r but the "
                    "connecting peer authenticated as %r. Cross-owner "
                    "re-registration is not allowed — remove the stale "
                    "registration or reset the host id.",
                    host_id,
                    existing.user_id,
                    tunnel_owner,
                )
                # Don't name the existing owner to this peer: in a multi-user
                # server that discloses another account's identity. The log
                # above carries the detail for the operator.
                await _refuse_upgrade(
                    ws,
                    status=409,
                    reason=(
                        "This machine is already registered to a different "
                        "account on this server. An administrator must remove "
                        "the existing host registration, or reset this host's "
                        "id, before it can reconnect."
                    ),
                )
                return

        await ws.accept(
            headers=[
                (
                    SERVER_CAPABILITIES_HEADER.lower().encode("ascii"),
                    ",".join(SERVER_CAPABILITIES).encode("ascii"),
                )
            ]
        )
        conn: HostConnection | None = None
        host_persisted = False
        stage = "hello"
        connected_at = time.monotonic()
        ended_by: str | None = None
        disconnect_error: BaseException | None = None
        disconnect_attrs: dict[str, Any] | None = None

        def connection_attrs() -> dict[str, Any]:
            if disconnect_attrs is not None:
                return {
                    **disconnect_attrs,
                    "ended_by": ended_by,
                    **(conn.diagnostics.snapshot() if conn else {}),
                }
            return {
                "host_id": host_id,
                "connection_id": conn.hello.connection_id if conn else None,
                "connection_age_s": round(time.monotonic() - connected_at, 3),
                "ended_by": ended_by,
                "retirement_reason": conn.retirement_reason if conn else None,
                "sender_end_reason": conn.sender_end_reason if conn else None,
                **(conn.diagnostics.snapshot() if conn else {}),
            }

        def report_diagnostics() -> None:
            _logger.warning(
                "Host %s tunnel scheduling or send delay",
                host_id,
                extra=debug_event("host_tunnel_health", **connection_attrs()),
            )

        try:
            raw = await receive_tunnel_hello(ws, peer_kind="host", peer_id=host_id)
            if raw is None:
                return
            hello_received_at = time.monotonic()
            frame = decode_host_frame(raw)
            if not isinstance(frame, HostHelloFrame):
                error = "expected host.hello frame"
                await _send_connection_error(ws, stage="hello", error=error)
                await ws.close(code=4001, reason=error)
                return

            stage = "protocol"
            remote_major = frame.frame_protocol_version
            if remote_major != SUPPORTED_FRAME_PROTOCOL_MAJOR:
                error = (
                    f"frame_protocol_version mismatch: "
                    f"server supports {SUPPORTED_FRAME_PROTOCOL_MAJOR}, "
                    f"host sent {remote_major}"
                )
                await _send_connection_error(ws, stage="protocol", error=error)
                await ws.close(code=4002, reason=error)
                return

            stage = "duplicate_host"
            # Server-provisioned sandboxes are replaced by the server itself.
            # An idle host only sends frames in reply to pings, so the registered
            # host is live for as long as its own ping loop allows; the current
            # cadence covers one whose loop hasn't published a window yet.
            newer = (
                None
                if managed_token is not None
                else host_registry.live_newer_duplicate(
                    host_id,
                    frame,
                    tunnel_owner,
                    max_silence_s=host_ping_interval_s(ws.app.state) * PING_MISS_THRESHOLD,
                )
            )
            if newer is not None:
                _logger.warning(
                    "Refusing host %s version %s (name=%s): version %s (name=%s) is "
                    "already connected with this host id",
                    host_id,
                    frame.version,
                    frame.name,
                    newer.hello.version,
                    newer.hello.name,
                )
                # Non-retryable, so a host that understands the frame exits
                # instead of reconnecting.
                await _send_connection_error(
                    ws,
                    stage="duplicate_host",
                    error=(
                        f"A newer Omnigent host ({newer.hello.version}, "
                        f"{newer.hello.name!r}) is already connected with this "
                        f"host id, so this older host ({frame.version}) was "
                        "refused. Stop this host process; only one host per "
                        "host id can be connected."
                    ),
                )
                await ws.close(code=4009, reason="older duplicate host")
                return

            stage = "registration"
            persisted_host = await asyncio.to_thread(
                host_store.upsert_on_connect,
                host_id=host_id,
                name=frame.name,
                user_id=tunnel_owner,
                allow_host_id_reown=allow_host_id_reown,
                configured_harnesses=frame.configured_harnesses,
                managed_token=managed_token,
            )
            host_persisted = True
            if persisted_host.account_generation is not None:
                from omnigent.db.account_authority import bind_account_authority

                bind_account_authority(tunnel_owner, persisted_host.account_generation)

            stage = "registry"
            send_profile_setup = (
                chrome_profile_setup is not None
                and CAP_CHROME_PROFILE_SETUP in frame.capabilities
                # A setting with only copy_sign_in_domains is invalid to an older host,
                # which would then drop its own setting for it.
                and (
                    chrome_profile_setup.guides_sign_in
                    or CAP_CHROME_COPY_SIGN_INS in frame.capabilities
                )
                and (
                    await asyncio.to_thread(
                        deployment_gate_enabled,
                        chrome_browser_profile_setup_enabled,
                        CHROME_BROWSER_PROFILE_SETUP_GATE,
                    )
                    if callable(chrome_browser_profile_setup_enabled)
                    else bool(chrome_browser_profile_setup_enabled)
                )
            )
            conn = host_registry.register(
                host_id,
                ws,
                frame,
                owner=tunnel_owner,
                # A resolved launch token is proof this is a server-provisioned
                # sandbox, not a user machine reconnecting on a managed host id.
                registered_with_managed_token=managed_token is not None,
            )
            # Delivered on the handshake, never persisted: a replica that just
            # started learns the host's gateway backing here, so a server
            # restart converges as soon as each host reconnects.
            host_registry.record_gateway_inference(host_id, frame.gateway_inference)
            if chrome_profile_setup is not None and send_profile_setup:
                # Queued ahead of any launch, so every runner the host spawns gets it.
                # A host that predates `*_match` reads every pattern as a regex.
                sent_setup = (
                    chrome_profile_setup
                    if CAP_CHROME_PROFILE_SETUP_CONFIG in frame.capabilities
                    else chrome_profile_setup.regex_only()
                )
                conn.enqueue(
                    encode_host_frame(
                        HostChromeProfileSetupSettingsFrame(
                            profile_setup=sent_setup.to_json_object()
                        )
                    )
                )
            stage = "connected"
            ping_interval_s = host_ping_interval_s(ws.app.state)
            ping_window = _PingSilenceWindow(ping_interval_s)
            conn.liveness_window_s = ping_window.window_s
            conn.ping_gap_s = ping_window.gap_s
            conn.diagnostics.settings.update(
                tunnel_side="server",
                app_ping_interval_s=ping_interval_s,
                app_silence_timeout_s=conn.liveness_window_s,
                protocol_keepalive_source="unavailable_from_asgi",
            )
            conn.diagnostics.frame_received()
            # Splits the time since accept: waiting on the host, then registering it here.
            hello_wait_ms = round((hello_received_at - connected_at) * 1000)
            registration_ms = round((time.monotonic() - hello_received_at) * 1000)
            _logger.info(
                "Host %s connected (version=%s, name=%s, runners=%s, process_age_ms=%s, "
                "hello_wait_ms=%s, registration_ms=%s)",
                host_id,
                frame.version,
                frame.name,
                frame.runners,
                frame.process_age_ms,
                hello_wait_ms,
                registration_ms,
                extra=debug_event(
                    "host_tunnel",
                    phase="connected",
                    version=frame.version,
                    process_age_ms=frame.process_age_ms,
                    hello_wait_ms=hello_wait_ms,
                    registration_ms=registration_ms,
                    **connection_attrs(),
                ),
            )

            async with contextlib.AsyncExitStack() as diagnostics_cleanup:
                await diagnostics_cleanup.enter_async_context(
                    conn.diagnostics.monitoring(
                        report_diagnostics, connection_id=frame.connection_id
                    )
                )
                sender_task = asyncio.create_task(
                    _sender_loop(ws, conn),
                    name=f"host-sender:{host_id}",
                )
                heartbeat_requested = asyncio.Event()
                if managed_token_ttl_s is not None:
                    heartbeat_requested.set()
                heartbeat_task = asyncio.create_task(
                    _heartbeat_loop(
                        heartbeat_requested,
                        host_id=host_id,
                        host_store=host_store,
                        connection_id=frame.connection_id,
                        managed_token=managed_token,
                        token_ttl_s=managed_token_ttl_s,
                        # The ping loop's own cadence, so the hook is still read once a tick.
                        max_gap_s=lambda: host_heartbeat_max_gap_s(
                            ws.app.state, ping_window.interval_s
                        ),
                    ),
                    name=f"host-heartbeat:{host_id}",
                )
                ping_task = asyncio.create_task(
                    _ping_loop(ws, conn, host_id, heartbeat_requested, ping_window),
                    name=f"host-ping:{host_id}",
                )
                receive_task = asyncio.create_task(
                    _receive_loop(
                        ws,
                        conn,
                        host_id,
                        host_store,
                        host_registry,
                        runner_exit_reports,
                        on_runner_exited,
                        on_host_update,
                        on_session_recovery,
                    ),
                    name=f"host-receive:{host_id}",
                )
                account_probe_task: asyncio.Task[None] | None = None
                if CAP_HARNESS_ACCOUNTS in frame.capabilities and harness_install_enabled(
                    harness_install
                ):
                    account_probe_task = asyncio.create_task(
                        _probe_accounts_after_connect(host_registry, conn),
                        name=f"host-account-probe:{host_id}",
                    )

                try:
                    if on_host_connect is not None:
                        try:
                            await asyncio.wait_for(
                                on_host_connect(host_id, tunnel_owner),
                                timeout=30.0,
                            )
                        except TimeoutError:
                            _logger.warning(
                                "on_host_connect callback timed out for %s",
                                host_id,
                            )
                        except Exception:
                            _logger.exception(
                                "on_host_connect callback failed for %s",
                                host_id,
                            )

                    done, _pending = await asyncio.wait(
                        {sender_task, ping_task, receive_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    ended_by = ",".join(sorted(t.get_name().split(":", 1)[0] for t in done))
                    for task in done:
                        exc = task.exception() if not task.cancelled() else None
                        if exc is not None:
                            raise exc
                finally:
                    conn.diagnostics.freeze()
                    disconnect_attrs = connection_attrs()
                    # Shield teardown from ASGI cancellation, but do not let a
                    # stalled dependency hold shutdown indefinitely.
                    try:
                        cleanup_tasks = [sender_task, ping_task, receive_task, heartbeat_task]
                        if conn.recovery_task is not None:
                            cleanup_tasks.append(conn.recovery_task)
                        if account_probe_task is not None:
                            cleanup_tasks.append(account_probe_task)
                        for task in cleanup_tasks:
                            task.cancel()
                        try:
                            with anyio.move_on_after(
                                _DISCONNECT_CLEANUP_TIMEOUT_S, shield=True
                            ) as cleanup_scope:
                                await asyncio.gather(
                                    *cleanup_tasks,
                                    return_exceptions=True,
                                )
                        finally:
                            with anyio.move_on_after(
                                _DISCONNECT_CLEANUP_TIMEOUT_S, shield=True
                            ) as offline_scope:
                                # A replaced connection must not mark its successor offline.
                                if host_registry.deregister(host_id, conn=conn):
                                    offline_cancelled = threading.Event()
                                    try:
                                        await asyncio.to_thread(
                                            host_store.set_offline,
                                            host_id,
                                            cancelled=offline_cancelled.is_set,
                                        )
                                    except Exception:
                                        _logger.exception(
                                            "Failed to mark host %s offline after disconnect",
                                            host_id,
                                        )
                                    finally:
                                        offline_cancelled.set()
                        if cleanup_scope.cancel_called or offline_scope.cancel_called:
                            # The row ages out via its liveness TTL if persistence stalls.
                            _logger.warning("Timed out cleaning up host %s", host_id)
                    finally:
                        with anyio.move_on_after(
                            _DISCONNECT_CLEANUP_TIMEOUT_S, shield=True
                        ) as diagnostics_scope:
                            try:
                                await diagnostics_cleanup.aclose()
                            except Exception:
                                _logger.exception("Failed to close host %s diagnostics", host_id)
                        if diagnostics_scope.cancel_called:
                            _logger.warning("Timed out closing host %s diagnostics", host_id)
                    if on_host_disconnect is not None:
                        with anyio.move_on_after(
                            _DISCONNECT_CLEANUP_TIMEOUT_S, shield=True
                        ) as callback_scope:
                            try:
                                await on_host_disconnect(host_id, tunnel_owner)
                            except Exception:
                                _logger.exception(
                                    "on_host_disconnect callback failed for %s",
                                    host_id,
                                )
                        if callback_scope.cancel_called:
                            _logger.warning(
                                "on_host_disconnect callback timed out for %s", host_id
                            )

        except asyncio.CancelledError as exc:
            disconnect_error = exc
            ended_by = "handler_cancelled"
            raise
        except WebSocketDisconnect as exc:
            disconnect_error = exc
            # Only run disconnect cleanup if we actually registered this
            # host on THIS connection. A connect that failed before
            # register — e.g. the upsert IntegrityError when a peer
            # connects with another owner's host_id — must not deregister
            # or flip that owner's host offline (cross-user DoS).
            if conn is not None:
                if host_registry.deregister(host_id, conn=conn):
                    await asyncio.to_thread(host_store.set_offline, host_id)
                if on_host_disconnect is not None:
                    try:
                        await on_host_disconnect(host_id, tunnel_owner)
                    except Exception:
                        _logger.exception(
                            "on_host_disconnect callback failed for %s",
                            host_id,
                        )
        except Exception as exc:
            disconnect_error = exc
            name_conflict = isinstance(exc, HostNameConflictError)
            if name_conflict:
                _logger.warning(
                    "Refusing host %s registration: %s",
                    host_id,
                    exc,
                    extra=debug_event(
                        "host_tunnel", phase="error", stage=stage, **connection_attrs()
                    ),
                )
            else:
                _logger.exception(
                    "Host tunnel error for %s",
                    host_id,
                    extra=debug_event(
                        "host_tunnel", phase="error", stage=stage, **connection_attrs()
                    ),
                )
            retryable = not name_conflict and stage in {"registration", "registry", "connected"}
            close_code = 4009 if name_conflict else 4005
            close_reason = "duplicate host name" if name_conflict else "host connection failed"
            await _send_connection_error(
                ws,
                stage=stage,
                error=str(exc),
                retryable=retryable,
            )
            if conn is not None:
                conn.close_requested_code = close_code
                conn.close_requested_reason = close_reason
            with contextlib.suppress(Exception):
                await ws.close(code=close_code, reason=close_reason)
            if conn is not None:
                if host_registry.deregister(host_id, conn=conn):
                    await asyncio.to_thread(host_store.set_offline, host_id)
            elif host_persisted:
                await asyncio.to_thread(host_store.set_offline, host_id)
        finally:
            if conn is not None or disconnect_error is not None:
                log = _logger.info
                # A normal or going-away close (host stop, restart) is expected.
                clean_close = (
                    isinstance(disconnect_error, WebSocketDisconnect)
                    and disconnect_error.code in _CLEAN_CLOSE_CODES
                )
                if (
                    disconnect_error is not None
                    and not isinstance(disconnect_error, asyncio.CancelledError)
                    and not clean_close
                ):
                    log = _logger.warning
                log(
                    "Host %s disconnected",
                    host_id,
                    extra=debug_event(
                        "host_tunnel",
                        phase="disconnected",
                        stage=stage,
                        **connection_attrs(),
                        error_type=type(disconnect_error).__name__ if disconnect_error else None,
                        close_code=(
                            disconnect_error.code
                            if isinstance(disconnect_error, WebSocketDisconnect)
                            else None
                        ),
                        close_reason=(
                            disconnect_error.reason
                            if isinstance(disconnect_error, WebSocketDisconnect)
                            else None
                        ),
                        close_requested_code=conn.close_requested_code if conn else None,
                        close_requested_reason=conn.close_requested_reason if conn else None,
                    ),
                )

    return router


async def _send_connection_error(
    ws: WebSocket,
    *,
    stage: str,
    error: str,
    retryable: bool = False,
) -> None:
    """Best-effort error report while the accepted WebSocket is writable."""
    message = error or "unknown server error"
    with contextlib.suppress(Exception):
        await ws.send_text(
            encode_host_frame(
                HostConnectionErrorFrame(
                    stage=stage,
                    error=message,
                    retryable=retryable,
                )
            )
        )


async def _refuse_upgrade(ws: WebSocket, *, status: int, reason: str) -> None:
    """Refuse a WebSocket upgrade before ``accept()`` with a real HTTP status.

    Uses the WebSocket Denial Response extension so the host sees a
    specific status (e.g. ``409``) instead of the generic ``403`` a plain
    pre-accept close yields; falls back to a close when the server doesn't
    advertise the extension.

    :param ws: The unaccepted WebSocket.
    :param status: HTTP status for the denial response, e.g. ``409``.
    :param reason: Explanation, sent as the response body or close reason.
    """
    extensions = ws.scope.get("extensions") or {}
    if "websocket.http.response" in extensions:
        from starlette.responses import PlainTextResponse

        await ws.send_denial_response(PlainTextResponse(reason, status_code=status))
    else:
        await ws.close(code=4009, reason=reason)


async def _probe_accounts_after_connect(
    host_registry: HostRegistry,
    conn: HostConnection,
) -> None:
    """Best-effort initial account probe for a capable, feature-enabled host."""
    try:
        result = await host_registry.request_harness_accounts(
            conn,
            refresh_codex=False,
            timeout_s=_HARNESS_ACCOUNT_PROBE_TIMEOUT_S,
        )
        if result.get("status") != "ok":
            _logger.warning(
                "Initial harness account probe failed for host %s: %s",
                conn.host_id,
                result.get("error") or "unknown error",
            )
    except asyncio.CancelledError:
        raise
    except (ConnectionError, TimeoutError):
        _logger.warning("Initial harness account probe ended for host %s", conn.host_id)
    except Exception:
        _logger.exception("Initial harness account probe failed for host %s", conn.host_id)


async def _sender_loop(ws: WebSocket, conn: HostConnection) -> None:
    """Send queued frames on the WebSocket owner loop.

    :param ws: Accepted Starlette WebSocket.
    :param conn: Host connection whose outbound queue to drain.
    :returns: None when the queue is retired, or when the socket was
        closed by another task (ping timeout, retire) while a send
        raced it.
    """
    while True:
        frame = await conn.outbound_queue.get()
        if frame is None:
            conn.sender_end_reason = "queue_retired"
            return
        conn.diagnostics.dequeued(frame)
        try:
            # Host tunnels queue only JSON text; binary request-body chunks
            # exist only on runner tunnels.
            data = cast(str, frame.data)
            await conn.diagnostics.send(ws.send_text, data, app_ping_ts=frame.app_ping_ts)
        except RuntimeError:
            if WebSocketState.DISCONNECTED in (ws.application_state, ws.client_state):
                # A local close (ping timeout, retire) or the peer's close won the
                # race; the receive helper or closer reports the disconnect.
                _logger.debug("Host %s send raced a concurrent close", conn.host_id)
                conn.sender_end_reason = "send_after_close"
                return
            raise


def _import_session_queue_payload(
    total: int, session: HostImportedLocalSession, serialized_chars: int
) -> dict[str, Any]:
    """Build the pending-import queue payload for one streamed session.

    ``serialized_chars`` is the length of the session as the host sent it. The import
    loop sizes a save by it rather than encoding the items again.
    """
    return {
        "total": total,
        "external_session_id": session.external_session_id,
        "workspace": session.workspace,
        "items": session.items,
        "title": session.title,
        "source": session.source,
        "archived": session.archived,
        "serialized_chars": serialized_chars,
    }


class LazyImportSessionPayload(Mapping[str, Any]):
    """A reassembled chunked session's queue payload, decoded on first read.

    The host sends a batch faster than the server saves it, so the queue holds
    every session read so far. Chunked ones are the large ones, and decoded they
    take several times their JSON in memory, so they wait as text until the import
    loop takes one to save it (:meth:`take`). One that fails to decode reads as the
    ``{"total": ...}`` placeholder the import loop counts as one failed session, as an
    eagerly decoded one did. ``total`` is read without decoding.
    """

    __slots__ = ("_decoded", "_host_id", "_serialized_chars", "_text", "_total")

    def __init__(self, total: int, text: str, host_id: str) -> None:
        self._total = total
        self._text: str | None = text
        # Kept after the text is released: a save is sized by it once the session is taken.
        self._serialized_chars = len(text)
        self._host_id = host_id
        self._decoded: dict[str, Any] | None = None

    def _payload(self) -> dict[str, Any]:
        if self._decoded is None:
            text, self._text = self._text, None
            try:
                session = decode_imported_local_session_json(text or "")
            except ValueError as exc:
                _logger.warning(
                    "Host %s sent an unusable chunked import session: %s",
                    self._host_id,
                    exc,
                )
                self._decoded = {"total": self._total}
            else:
                self._decoded = _import_session_queue_payload(
                    self._total, session, self._serialized_chars
                )
        return self._decoded

    def take(self) -> dict[str, Any]:
        """Decode and hand the payload over, keeping no reference to it.

        Whatever still holds this object (a queue entry, a frame local) then pins
        nothing while the save runs. Call once.
        """
        payload = self._payload()
        self._decoded = {"total": self._total}
        return payload

    def __getitem__(self, key: str) -> Any:
        if key == "total":
            return self._total
        return self._payload()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload())

    def __len__(self) -> int:
        return len(self._payload())


def _stop_import_progress_if_gated_off(
    host_registry: HostRegistry, conn: HostConnection, request_id: str
) -> None:
    """Stop a host's progress frames for an import once ``import_progress`` is off.

    Called as each progress frame arrives, so the stop does not wait for the import's
    saves to free a slot. Only an import that asked for progress is checked, and the
    stop is sent once.
    """
    if request_id not in conn.pending_import_progress or import_progress_enabled():
        return
    conn.pending_import_progress.discard(request_id)
    with contextlib.suppress(ConnectionError):
        host_registry.send_text(
            conn,
            encode_host_frame(HostImportLocalProgressStopFrame(request_id=request_id)),
        )


async def _recover_sessions(
    callback: Callable[[HostConnection, list[str]], Coroutine[Any, Any, None]],
    connection: HostConnection,
    runners: list[str],
) -> None:
    try:
        await callback(connection, runners)
    except Exception:
        _logger.exception("Session recovery request failed for host %s", connection.host_id)


async def _receive_loop(
    ws: WebSocket,
    conn: HostConnection,
    host_id: str,
    host_store: HostStore,
    host_registry: HostRegistry,
    runner_exit_reports: RunnerExitReports | None,
    on_runner_exited: RunnerExitedCallback | None,
    on_host_update: Callable[[str, str | None], Awaitable[None]] | None,
    on_session_recovery: Callable[[HostConnection, list[str]], Coroutine[Any, Any, None]]
    | None = None,
) -> None:
    """Receive host frames and route results to pending futures.

    :param ws: Accepted Starlette WebSocket.
    :param conn: Host connection for resolving pending requests.
    :param host_id: Host id for logging.
    :param host_store: Persistent store receiving live readiness updates.
    :param host_registry: Live host registry, so a frame only refreshes
        liveness while ``conn`` is still the registered generation; it also
        receives the reported gateway-inference map (held in memory, never
        persisted).
    :param runner_exit_reports: Store for ``host.runner_exited``
        reports; ``None`` drops them.
    :param on_runner_exited: Callback fired with ``(host_id, runner_id,
        error)`` when a ``host.runner_exited`` frame arrives; ``None``
        logs the session-less ``runner_exited`` event here instead.
    :param on_host_update: Callback fired after readiness changes persist;
        ``None`` skips it.
    """
    # Per-request reassembly of chunked import sessions; buffers die with the
    # connection, so a tunnel drop can never leak a partial session.
    import_chunk_assemblers: dict[str, ImportLocalSessionChunkAssembler] = {}
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(
                code=message.get("code", 1000),
                reason=message.get("reason"),
            )
        conn.diagnostics.frame_received()
        raw = message.get("text")
        if not isinstance(raw, str):
            continue

        if not host_registry.mark_frame_seen(conn):
            # This connection was replaced or removed, so stop reading: marking
            # it alive would keep a host that nothing can reach looking healthy.
            return

        try:
            frame = decode_host_frame(raw)
        except ValueError:
            # The tunnel multiplexes host frames (host.*) and runner
            # keepalive frames (ping/pong) on the same socket.  Pong
            # replies are expected — the server sends pings via
            # encode_frame(PingFrame(...)) and the host responds with
            # a pong using the runner-tunnel encoding.
            try:
                runner_frame = decode_frame(raw)
            except ValueError as inner_exc:
                _logger.warning(
                    "Host %s sent malformed frame; dropping: %s",
                    host_id,
                    inner_exc,
                )
                continue
            if isinstance(runner_frame, PongFrame):
                conn.diagnostics.app_pong_received(runner_frame.ts)
                # Host-tunnel keepalive round-trip. DEBUG because pings are
                # frequent — opt in via log level. ``ts`` is epoch-ms stamped
                # when the server pinged, so now - ts is the daemon round-trip.
                _logger.debug(
                    "host %s tunnel keepalive: pong rtt=%dms",
                    host_id,
                    int(time.time() * 1000) - runner_frame.ts,
                )
                continue
            _logger.warning(
                "Host %s sent unexpected runner frame; dropping: kind=%s",
                host_id,
                type(runner_frame).__name__,
            )
            continue

        if isinstance(frame, HostRecoverSessionsFrame):
            if (
                on_session_recovery is not None
                and conn.hello.recover_interrupted_sessions
                and host_registry.get(host_id) is conn
                and (conn.recovery_task is None or conn.recovery_task.done())
            ):
                conn.recovery_task = asyncio.create_task(
                    _recover_sessions(on_session_recovery, conn, frame.runners),
                    name=f"host-recovery:{host_id}",
                )
            continue

        if isinstance(frame, HostDiskStatusFrame):
            conn.disk_status = frame
            conn.disk_checked_at = time.time()
            if on_host_update is not None:
                try:
                    await on_host_update(host_id, conn.owner)
                except Exception:
                    _logger.exception("on_host_update callback failed for %s", host_id)
            continue

        if isinstance(frame, HostHarnessReadinessFrame):
            await asyncio.to_thread(
                host_store.update_harness_readiness,
                host_id,
                frame.configured_harnesses,
            )
            conn.hello.configured_harnesses = dict(frame.configured_harnesses)
            if frame.harness_accounts is not None:
                conn.hello.harness_accounts = dict(frame.harness_accounts)
            conn.hello.gateway_inference = (
                dict(frame.gateway_inference) if frame.gateway_inference is not None else None
            )
            host_registry.record_gateway_inference(host_id, frame.gateway_inference)
            if on_host_update is not None:
                try:
                    await on_host_update(host_id, conn.owner)
                except Exception:
                    _logger.exception("on_host_update callback failed for %s", host_id)
            continue

        if isinstance(frame, HostLaunchRunnerResultFrame):
            future = conn.pending_launches.pop(frame.request_id, None)
            if future is not None and not future.done():
                future.set_result(
                    {
                        "status": frame.status,
                        "runner_id": frame.runner_id,
                        "error": frame.error,
                        "error_code": frame.error_code,
                        "workspace_recreated": frame.workspace_recreated,
                    }
                )
            continue

        if isinstance(frame, HostStopRunnerResultFrame):
            future = conn.pending_stops.pop(frame.request_id, None)
            if future is not None and not future.done():
                future.set_result({"status": frame.status, "error": frame.error})
            continue

        if isinstance(frame, HostRunnerExitedFrame):
            # One-way report: a runner this host spawned died unexpectedly. Stash
            # the cause so the runner status endpoint can answer "offline, and
            # here is why" to the client still waiting for the runner to connect.
            if runner_exit_reports is not None:
                runner_exit_reports.record(
                    frame.runner_id,
                    frame.error,
                    conn.owner,
                    had_connected=frame.had_connected,
                    workspace_id=tenant_scope_workspace_id(conn.workspace_id),
                )
            if on_runner_exited is None:
                log_runner_exited(host_id, frame.runner_id, frame.error)
            else:
                # Only failure signal for a runner that crashed before connecting
                # its tunnel; the callback resolves bound sessions and logs the event.
                try:
                    await on_runner_exited(host_id, frame.runner_id, frame.error)
                except Exception:
                    # One failed report must not tear down the tunnel for every runner.
                    _logger.exception(
                        "on_runner_exited callback failed for %s/%s", host_id, frame.runner_id
                    )
            continue

        if isinstance(frame, HostRunnerStatusResultFrame):
            status_future = conn.pending_runner_status.pop(frame.request_id, None)
            if status_future is not None and not status_future.done():
                status_future.set_result({"status": frame.status})
            continue

        if isinstance(frame, HostStatResultFrame):
            stat_future = conn.pending_stats.pop(frame.request_id, None)
            if stat_future is not None and not stat_future.done():
                stat_future.set_result(
                    {
                        "status": frame.status,
                        "exists": frame.exists,
                        "type": frame.type,
                        "canonical_path": frame.canonical_path,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostListDirResultFrame):
            list_future = conn.pending_list_dirs.pop(frame.request_id, None)
            if list_future is not None and not list_future.done():
                list_future.set_result(
                    {
                        "status": frame.status,
                        "entries": [
                            {
                                "name": entry.name,
                                "path": entry.path,
                                "type": entry.type,
                                "bytes": entry.bytes,
                                "modified_at": entry.modified_at,
                            }
                            for entry in frame.entries
                        ],
                        "has_more": frame.has_more,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostCreateWorktreeResultFrame):
            create_wt_future = conn.pending_create_worktrees.pop(frame.request_id, None)
            if create_wt_future is not None and not create_wt_future.done():
                create_wt_future.set_result(
                    {
                        "status": frame.status,
                        "worktree_path": frame.worktree_path,
                        "workspace": frame.workspace,
                        "branch": frame.branch,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostRemoveWorktreeResultFrame):
            remove_wt_future = conn.pending_remove_worktrees.pop(frame.request_id, None)
            if remove_wt_future is not None and not remove_wt_future.done():
                remove_wt_future.set_result(
                    {
                        "status": frame.status,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostListWorktreesResultFrame):
            list_wt_future = conn.pending_list_worktrees.pop(frame.request_id, None)
            if list_wt_future is not None and not list_wt_future.done():
                list_wt_future.set_result(
                    {
                        "status": frame.status,
                        "worktrees": frame.worktrees,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostCreateDirResultFrame):
            create_dir_future = conn.pending_create_dirs.pop(frame.request_id, None)
            if create_dir_future is not None and not create_dir_future.done():
                create_dir_future.set_result(
                    {
                        "status": frame.status,
                        "path": frame.path,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostCloneRepositoryResultFrame):
            clone_future = conn.pending_clones.pop(frame.request_id, None)
            if clone_future is not None and not clone_future.done():
                clone_future.set_result(
                    {
                        "status": frame.status,
                        "path": frame.path,
                        "error": frame.error,
                        "error_code": frame.error_code,
                    }
                )
            continue

        if isinstance(frame, HostInstallHarnessResultFrame):
            install_future = conn.pending_installs.pop(frame.request_id, None)
            if install_future is not None and not install_future.done():
                install_future.set_result(
                    {
                        "status": frame.status,
                        "configured_harnesses": frame.configured_harnesses,
                        "harness_accounts": frame.harness_accounts,
                        "version": frame.version,
                        "gateway_inference": frame.gateway_inference,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostRefreshHarnessesResultFrame):
            refresh_future = conn.pending_harness_refreshes.pop(frame.request_id, None)
            if refresh_future is not None and not refresh_future.done():
                refresh_future.set_result(
                    {
                        "status": frame.status,
                        "configured_harnesses": frame.configured_harnesses,
                        "harness_accounts": frame.harness_accounts,
                        "gateway_inference": frame.gateway_inference,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostProbeAccountsResultFrame):
            if frame.status == "ok" and frame.harness_accounts is not None:
                update_harness_accounts(conn, frame.harness_accounts)
                if on_host_update is not None:
                    try:
                        await on_host_update(host_id, conn.owner)
                    except Exception:
                        _logger.exception("on_host_update callback failed for %s", host_id)
            probe_future = conn.pending_harness_account_probes.pop(frame.request_id, None)
            if probe_future is not None and not probe_future.done():
                probe_future.set_result(
                    {
                        "status": frame.status,
                        "harness_accounts": frame.harness_accounts,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostHarnessLoginResultFrame):
            login_future = conn.pending_harness_login_starts.pop(frame.request_id, None)
            if login_future is not None and not login_future.done():
                login_future.set_result(
                    {
                        "status": frame.status,
                        "login_id": frame.login_id,
                        "verification_url": frame.verification_url,
                        "user_code": frame.user_code,
                        "expires_at": frame.expires_at,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(
            frame,
            HostChromeProfileSetupResultFrame
            | HostChromeProfileSetupCancelResultFrame
            | HostChromeProfileSetupStatusResultFrame
            | HostChromeProfileResetResultFrame
            | HostChromeProfileSetupConfigResultFrame
            | HostChromeCopySignInsResultFrame
            | HostChromeBrowserConfigResultFrame,
        ):
            if isinstance(frame, HostChromeProfileSetupResultFrame):
                pending = conn.pending_chrome_profile_setup_starts
            elif isinstance(frame, HostChromeProfileSetupCancelResultFrame):
                pending = conn.pending_chrome_profile_setup_cancels
            elif isinstance(frame, HostChromeProfileSetupStatusResultFrame):
                pending = conn.pending_chrome_profile_setup_statuses
            elif isinstance(frame, HostChromeProfileSetupConfigResultFrame):
                pending = conn.pending_chrome_profile_setup_configs
            elif isinstance(frame, HostChromeCopySignInsResultFrame):
                pending = conn.pending_chrome_copy_sign_ins
            elif isinstance(frame, HostChromeBrowserConfigResultFrame):
                pending = conn.pending_chrome_browser_configs
            else:
                pending = conn.pending_chrome_profile_resets
            chrome_future = pending.pop(frame.request_id, None)
            if chrome_future is not None and not chrome_future.done():
                chrome_future.set_result(dataclasses.asdict(frame))
            continue

        if isinstance(frame, HostChromeProfileSetupCompletedFrame):
            # The host's state file is the record; runners show it in the tab.
            _logger.info(
                "Chrome browser setup on host %s %s",
                host_id,
                "finished" if frame.success else f"ended: {frame.reason}",
            )
            continue

        if isinstance(frame, HostHarnessLoginCancelResultFrame):
            cancel_future = conn.pending_harness_login_cancels.pop(frame.request_id, None)
            if cancel_future is not None and not cancel_future.done():
                cancel_future.set_result({"status": frame.status, "error": frame.error})
            continue

        if isinstance(frame, HostHarnessLoginCompletedFrame):
            state = conn.harness_logins.get(frame.login_id)
            if state is not None and state.status == "pending":
                state.status = (
                    "succeeded" if frame.success else "expired" if frame.expired else "failed"
                )
                state.expired = frame.expired
                state.error = frame.error
                state.terminal_at = int(time.time())
                state.terminal_event.set()
                state.configured_harnesses = frame.configured_harnesses
                state.harness_accounts = frame.harness_accounts
                conn.active_harness_logins.pop(state.harness, None)
                if frame.configured_harnesses is not None:
                    await asyncio.to_thread(
                        host_store.update_harness_readiness,
                        host_id,
                        frame.configured_harnesses,
                    )
                    conn.hello.configured_harnesses = dict(frame.configured_harnesses)
                    if frame.harness_accounts is not None:
                        update_harness_accounts(conn, frame.harness_accounts)
                    if on_host_update is not None:
                        try:
                            await on_host_update(host_id, conn.owner)
                        except Exception:
                            _logger.exception("on_host_update callback failed for %s", host_id)
            continue

        if isinstance(frame, HostHarnessLogoutResultFrame):
            logout_future = conn.pending_harness_logouts.pop(frame.request_id, None)
            if logout_future is not None and not logout_future.done():
                logout_future.set_result(
                    {
                        "status": frame.status,
                        "configured_harnesses": frame.configured_harnesses,
                        "harness_accounts": frame.harness_accounts,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostStoreSecretResultFrame):
            secret_future = conn.pending_secret_writes.pop(frame.request_id, None)
            if secret_future is not None and not secret_future.done():
                secret_future.set_result(
                    {
                        "status": frame.status,
                        "configured_harnesses": frame.configured_harnesses,
                        "harness_accounts": frame.harness_accounts,
                        "gateway_inference": frame.gateway_inference,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostDetectCredentialsResultFrame):
            detect_future = conn.pending_credential_detects.pop(frame.request_id, None)
            if detect_future is not None and not detect_future.done():
                detect_future.set_result({"credentials": frame.credentials})
            continue

        if isinstance(frame, HostWorkspaceReplyFrame):
            deliver_workspace_reply(conn, frame)
            continue

        if isinstance(frame, HostFsResultFrame):
            fs_future = conn.pending_fs_requests.pop(frame.request_id, None)
            if fs_future is not None and not fs_future.done():
                fs_future.set_result(
                    {
                        "status": frame.status,
                        "payload": frame.payload,
                        "error_status": frame.error_status,
                        "error_code": frame.error_code,
                        "error": frame.error,
                    }
                )
            continue

        if isinstance(frame, HostModelOptionsResultFrame):
            model_future = conn.pending_model_options.pop(frame.request_id, None)
            if model_future is not None and not model_future.done():
                model_future.set_result(
                    {
                        "status": frame.status,
                        "models": frame.models,
                        "routable_models": frame.routable_models,
                        "error": frame.error,
                    }
                )
            continue
        if isinstance(frame, HostSkillsResultFrame):
            skills_future = conn.pending_skills.pop(frame.request_id, None)
            if skills_future is not None and not skills_future.done():
                skills_future.set_result(frame)
            continue
        if isinstance(frame, HostHarnessStartupResultFrame):
            startup_future = conn.pending_harness_startup.pop(frame.request_id, None)
            if startup_future is not None and not startup_future.done():
                startup_future.set_result(frame.startup)
            continue
        if isinstance(frame, HostSetMcpServerEnabledResultFrame):
            enabled_future = conn.pending_mcp_server_enabled.pop(frame.request_id, None)
            if enabled_future is not None and not enabled_future.done():
                enabled_future.set_result(frame)
            continue
        if isinstance(frame, HostMcpServersResultFrame):
            mcp_future = conn.pending_mcp_servers.pop(frame.request_id, None)
            if mcp_future is not None and not mcp_future.done():
                mcp_future.set_result(frame)
            continue
        if isinstance(frame, HostPluginsResultFrame):
            plugins_future = conn.pending_plugins.pop(frame.request_id, None)
            if plugins_future is not None and not plugins_future.done():
                plugins_future.set_result(frame)
            continue
        if isinstance(frame, HostSkillContentResultFrame):
            content_future = conn.pending_skill_content.pop(frame.request_id, None)
            if content_future is not None and not content_future.done():
                content_future.set_result(frame)
            continue
        if isinstance(frame, HostMcpToolsResultFrame):
            tools_future = conn.pending_mcp_tools.pop(frame.request_id, None)
            if tools_future is not None and not tools_future.done():
                tools_future.set_result(frame)
            continue
        if isinstance(frame, HostImportLocalSessionFrame):
            queue = conn.pending_import_local.get(frame.request_id)
            if queue is not None:
                queue.put_nowait(
                    (
                        "session",
                        # The frame's text, envelope included, is at least the session's own JSON.
                        _import_session_queue_payload(frame.total, frame.session, len(raw)),
                    )
                )
            continue
        if isinstance(frame, HostImportLocalSessionChunkFrame):
            queue = conn.pending_import_local.get(frame.request_id)
            if queue is None:
                # Never allocate memory for an unsolicited or expired request.
                import_chunk_assemblers.pop(frame.request_id, None)
                continue

            # Every slice proves the host is making progress. Feed the request
            # queue so a large session on a slow tunnel cannot hit the
            # inter-session timeout while chunks are actively arriving.
            queue.put_nowait(("progress", {}))

            assembler = import_chunk_assemblers.setdefault(
                frame.request_id, ImportLocalSessionChunkAssembler()
            )
            if assembler.opens_new_session(frame):
                # The previous session never sent its final slice: count it as
                # failed on its own so this one still assembles.
                _logger.warning(
                    "Host %s started a chunked import session before finishing the previous one",
                    host_id,
                )
                queue.put_nowait(("session", {"total": frame.total}))
            # Every in-flight request on this connection shares one buffer cap.
            buffered_elsewhere = sum(
                candidate.buffered_chars
                for request_id, candidate in import_chunk_assemblers.items()
                if request_id != frame.request_id
            )
            try:
                session_json = assembler.add_text(
                    frame,
                    budget=IMPORT_SESSION_MAX_CONNECTION_REASSEMBLED_CHARS - buffered_elsewhere,
                )
            except ValueError as exc:
                _logger.warning(
                    "Host %s sent an unusable chunked import session: %s",
                    host_id,
                    exc,
                )
                # A payload with no external_session_id makes the import loop
                # count one failed session and continue, keeping the stream
                # (and the rest of the batch) alive.
                queue.put_nowait(("session", {"total": frame.total}))
                continue
            if session_json is None:
                continue
            queue.put_nowait(
                ("session", LazyImportSessionPayload(frame.total, session_json, host_id))
            )
            continue
        if isinstance(frame, HostImportLocalProgressFrame):
            queue = conn.pending_import_local.get(frame.request_id)
            if queue is not None:
                queue.put_nowait(
                    (
                        "progress",
                        {"done": frame.done, "total": frame.total, "skipped": frame.skipped},
                    )
                )
            _stop_import_progress_if_gated_off(host_registry, conn, frame.request_id)
            continue
        if isinstance(frame, HostImportLocalDoneFrame):
            queue = conn.pending_import_local.get(frame.request_id)
            assembler = import_chunk_assemblers.pop(frame.request_id, None)
            if queue is not None and assembler is not None and assembler.in_progress:
                # A stream that ends before the final slice must count the
                # partial session as failed instead of silently dropping it.
                queue.put_nowait(("session", {"total": 0}))
            if queue is not None:
                queue.put_nowait(
                    (
                        "done",
                        {
                            "status": frame.status,
                            "error": frame.error,
                            "failed": frame.failed,
                            "failures": frame.failures,
                            "skipped": frame.skipped,
                            "import_code": frame.import_code,
                        },
                    )
                )
            continue

        _logger.debug(
            "Host %s sent unexpected frame type: %s",
            host_id,
            type(frame).__name__,
        )


async def _heartbeat_loop(
    requested: asyncio.Event,
    *,
    host_id: str,
    host_store: HostStore,
    connection_id: str | None = None,
    managed_token: str | None = None,
    token_ttl_s: int | None = None,
    max_gap_s: Callable[[], float | None] | None = None,
) -> None:
    """Persist liveness off the ping loop; renew tokens halfway through their TTL.

    Writes when a ping requests it. ``max_gap_s`` is read before each wait; when it
    returns a number, the writer also persists once that long passes without a
    request (see :func:`host_heartbeat_max_gap_s`), so the row stays fresh while
    the tunnel is up. ``None`` waits for the next request. Whatever the cadence,
    the connection writes at most once per ``PING_INTERVAL_S``
    (:class:`_HeartbeatWriteCap`). At the default 30 s pings, no write waits unless
    a slow write ran more than 5 s past the next ping; later writes then run up to
    25 s after their pings, still once per ping and 30 s apart.
    """
    failure_count = 0
    last_failure_log_at = 0.0
    next_token_renewal_at = 0.0
    heartbeat_cancelled = threading.Event()
    write_cap = _HeartbeatWriteCap()
    loop = asyncio.get_running_loop()
    while True:
        gap_s = max_gap_s() if max_gap_s is not None else None
        if gap_s is None:
            await requested.wait()
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(requested.wait(), timeout=gap_s)
        if (hold_s := write_cap.hold_s(loop.time())) > 0:
            await asyncio.sleep(hold_s)
        # Cleared after the hold, so requests made during it share this write.
        requested.clear()
        # A failed write keeps its slot too, so retries stay under the cap.
        write_cap.book(loop.time())
        started_at = time.monotonic()
        renewal_started_at = monotonic()
        renewal_ttl_s = token_ttl_s if renewal_started_at >= next_token_renewal_at else None
        try:
            # A late managed heartbeat must still match its live credential.
            if managed_token is not None:
                await asyncio.to_thread(
                    host_store.heartbeat,
                    host_id,
                    managed_token=managed_token,
                    token_ttl_s=renewal_ttl_s,
                    observed_at=now_epoch(),
                    cancelled=heartbeat_cancelled.is_set,
                )
            else:
                await asyncio.to_thread(host_store.heartbeat, host_id)
        except asyncio.CancelledError:
            heartbeat_cancelled.set()
            raise
        except Exception as exc:  # noqa: BLE001 -- persistence must not kill the tunnel
            failure_count += 1
            now = time.monotonic()
            if (
                failure_count == 1
                or now - last_failure_log_at >= _HEARTBEAT_FAILURE_LOG_INTERVAL_S
            ):
                _logger.warning(
                    "Host %s heartbeat persistence failed (%s; failure %d)",
                    host_id,
                    type(exc).__name__,
                    failure_count,
                    extra=debug_event(
                        "host_heartbeat_failed",
                        host_id=host_id,
                        connection_id=connection_id,
                        failure_count=failure_count,
                        error_type=type(exc).__name__,
                        duration_s=round(time.monotonic() - started_at, 3),
                        error_category=ErrorCategory.SERVER.value,
                        error_impact=ErrorImpact.TRANSIENT.value,
                        error_phase=ErrorPhase.UNKNOWN.value,
                    ),
                )
                last_failure_log_at = now
            continue

        if renewal_ttl_s is not None:
            next_token_renewal_at = renewal_started_at + renewal_ttl_s / 2
        if failure_count:
            _logger.info(
                "Host %s heartbeat persistence recovered after %d failure(s)",
                host_id,
                failure_count,
                extra=debug_event(
                    "host_heartbeat_recovered",
                    host_id=host_id,
                    connection_id=connection_id,
                    failure_count=failure_count,
                    duration_s=round(time.monotonic() - started_at, 3),
                    error_category=ErrorCategory.SERVER.value,
                    error_impact=ErrorImpact.TRANSIENT.value,
                    error_phase=ErrorPhase.UNKNOWN.value,
                ),
            )
            failure_count = 0
            last_failure_log_at = 0.0


class _PingSilenceWindow:
    """How long a host may stay silent: the intervals of its last few pings.

    The host is dead once it has answered none of its last ``PING_MISS_THRESHOLD``
    pings, so the window spans those pings' intervals, the current tick's sleep
    included. After a cadence change, a pong paced by the old cadence still fits.
    """

    def __init__(self, ping_interval_s: float) -> None:
        """Start from a steady cadence, since no ping has gone out yet.

        :param ping_interval_s: The cadence when the host connects, e.g. ``30.0``.
        """
        self._intervals_s: deque[float] = deque(
            [ping_interval_s] * PING_MISS_THRESHOLD, maxlen=PING_MISS_THRESHOLD
        )

    @property
    def interval_s(self) -> float:
        """The latest tick's cadence, or the connect cadence before one, e.g. ``30.0``."""
        return self._intervals_s[-1]

    @property
    def gap_s(self) -> float:
        """How long a healthy host goes without a frame, less one ping's round trip.

        The longer of the latest tick's sleep and the one before it: until the
        latest ping's answer arrives, the host's last frame answered the ping
        before it. A cadence cut therefore applies once a ping at the new cadence
        has gone out, e.g. ``30.0``.
        """
        return max(list(self._intervals_s)[-2:])

    @property
    def window_s(self) -> float:
        """The silence allowed now in seconds, e.g. ``90.0``."""
        # fsum keeps a steady cadence's window exactly PING_MISS_THRESHOLD intervals.
        return math.fsum(self._intervals_s)

    def next_tick(self, ping_interval_s: float) -> float:
        """Add one ping tick's interval and return the window that tick allows.

        :param ping_interval_s: The tick's sleep before its check, e.g. ``30.0``.
        :returns: The silence the tick allows in seconds, e.g. ``90.0``.
        """
        self._intervals_s.append(ping_interval_s)
        return self.window_s


async def _ping_loop(
    ws: WebSocket,
    conn: HostConnection,
    host_id: str,
    heartbeat_requested: asyncio.Event,
    window: _PingSilenceWindow,
) -> None:
    """Send pings every ping interval; declare dead after misses.

    Heartbeat persistence is signalled to a separate connection-owned worker,
    so a slow or failing store cannot delay application pings or tear down the
    socket route. The host's last-seen timestamp remains the liveness gate:
    when a dead host stops responding, the ping timeout still closes it.

    :param ws: Accepted Starlette WebSocket.
    :param conn: Host connection for timing checks.
    :param host_id: Host id for logging.
    :param heartbeat_requested: Event consumed by the heartbeat writer.
    :param window: The connection's silence window, started when it connected.
    """
    while True:
        ping_interval_s = host_ping_interval_s(ws.app.state)
        silence_timeout_s = window.next_tick(ping_interval_s)
        conn.liveness_window_s = silence_timeout_s
        conn.ping_gap_s = window.gap_s
        # Timeout diagnostics report the cadence and window this tick actually uses.
        conn.diagnostics.settings.update(
            app_ping_interval_s=ping_interval_s,
            app_silence_timeout_s=silence_timeout_s,
        )
        await asyncio.sleep(ping_interval_s)
        elapsed = time.monotonic() - conn.last_frame_monotonic
        if elapsed > silence_timeout_s:
            conn.close_requested_code = 4003
            conn.close_requested_reason = "ping timeout"
            # A sleeping or offline machine is expected; a stall of this
            # server's own loop is not.
            diagnostics = conn.diagnostics.snapshot()
            source = silence_source(elapsed, diagnostics)
            _logger.log(
                logging.WARNING if source == "local_event_loop" else logging.INFO,
                "Host %s missed %d ping intervals (%.0fs); declaring dead",
                host_id,
                PING_MISS_THRESHOLD,
                elapsed,
                extra=debug_event(
                    "host_ping_timeout",
                    host_id=host_id,
                    connection_id=conn.hello.connection_id,
                    silent_s=round(elapsed, 3),
                    silence_source=source,
                    close_requested_code=4003,
                    close_requested_reason="ping timeout",
                    **diagnostics,
                ),
            )
            with contextlib.suppress(RuntimeError):
                await ws.close(code=4003, reason="ping timeout")
            return
        # Keep persistence off this task: a slow/failing store must not delay
        # the application ping or terminate the socket route.
        heartbeat_requested.set()
        try:
            ping_ts = int(time.time() * 1000)
            conn.enqueue(encode_frame(PingFrame(ts=ping_ts)), app_ping_ts=ping_ts)
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "Host %s application ping enqueue failed",
                host_id,
                extra=debug_event(
                    "host_ping_failed",
                    host_id=host_id,
                    connection_id=conn.hello.connection_id,
                    error_type=type(exc).__name__,
                    **conn.diagnostics.snapshot(),
                ),
            )
            return
