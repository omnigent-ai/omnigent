"""Server-side WebSocket endpoint for runner tunnels (Phase 4/10).

Runners behind NAT connect here via outbound WebSocket. The server
pushes framed HTTP requests over the tunnel; the runner's ASGI
adapter dispatches them and frames responses back.

Per ``designs/RUNNER.md`` §2, the runner sends a ``hello`` frame
on connect advertising its version, harness capabilities, and env
types. The server validates ``frame_protocol_version`` for version-
skew enforcement (strict-major, loose-minor per §2 "Version skew").

The endpoint registers the runner in the :class:`TunnelRegistry`
which the :class:`WSTunnelTransport` uses to route requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
import weakref
from collections.abc import Awaitable, Callable, Mapping
from ipaddress import ip_address
from typing import cast

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from omnigent.debug_logging import add_audit_attrs, debug_event, set_current_user_id
from omnigent.errors import ErrorCategory, ErrorCode, ErrorImpact, ErrorPhase, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.transports.ws_tunnel.diagnostics import (
    TunnelDiagnosticAttrs,
    silence_source,
)
from omnigent.runner.transports.ws_tunnel.frames import (
    EVENT_INGEST_CAPABILITY,
    EventAckFrame,
    EventBatchFrame,
    EventReadyFrame,
    HelloFrame,
    PendingBodyChunk,
    PingFrame,
    PongFrame,
    WSCloseFrame,
    WSFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import (
    RunnerSession,
    TunnelEnd,
    TunnelRegistry,
    caller_workspace_id,
    runner_workspace_scope_enforced,
    warn_workspace_mismatch,
)
from omnigent.server import managed_host_keepalive, session_live_state, shutdown_state
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import fast_runner_liveness_enabled
from omnigent.server.host_registry import RunnerExitReports
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.tunnel_handshake import receive_tunnel_hello
from omnigent.server.websocket_protocol import RECEIVE_PROGRESS_EXTENSION

_logger = logging.getLogger(__name__)

SUPPORTED_FRAME_PROTOCOL_MAJOR = 1
PING_INTERVAL_S = 30.0
BYTE_PROGRESS_PING_INTERVAL_S = 5.0
PING_MISS_THRESHOLD = 3
BYTE_PROGRESS_PING_MISS_THRESHOLD = 9
_LOOP_STALL_TOLERANCE_S = 1.0
_PING_TIMEOUT_CLOSE_S = 1.0
RUNNER_ID_MISMATCH_CLOSE_CODE = 4004
_RUNNER_RECOVERY_SLOW_SEC = 30.0
# WebSocket close codes a runner sends on purpose: 1000 normal, 1001 going away.
_CLEAN_CLOSE_CODES = frozenset({1000, 1001})

# Lifetime of a managed runner's minted owner bearer (POST
# /v1/runners/{id}/token). Short by design: the runner re-mints on demand
# via its token factory, so a compromised sandbox's credential is usable
# only briefly, while a live session refreshes indefinitely with no cap.
_MANAGED_RUNNER_TOKEN_TTL_S = 1800


class _TunnelConnectionAttrs(TunnelDiagnosticAttrs):
    """Debug-log attributes joining a tunnel row to one runner connection.

    :param runner_id: Runner the tunnel belongs to.
    :param ended_by: Name of the helper task that observed the end, or
        ``None`` while the connection is live.
    :param connection_id: Runner-minted id from the hello frame, shared with
        the runner's own rows for this socket.
    :param connection_age_s: Seconds since the tunnel registered.
    :param last_frame_age_s: Seconds since the runner's last frame.
    """

    runner_id: str
    ended_by: str | None
    connection_id: str | None
    connection_age_s: float | None
    last_frame_age_s: float | None
    helper_outcomes: str | None
    receive_close_code: int | None
    asgi_client_state: str
    asgi_application_state: str


def _tunnel_helper_outcomes(
    tasks: list[asyncio.Task[None]], *, last_send_error_type: str | None = None
) -> tuple[str | None, int | None]:
    """Retain peer-close evidence even when another helper's error is raised first."""
    outcomes: dict[str, str] = {}
    receive_close_code: int | None = None
    for task in tasks:
        role = task.get_name().split(":", 1)[0].removeprefix("tunnel-")
        if role not in {"receive", "sender", "ping"}:
            continue
        if not task.done():
            outcomes[role] = "pending"
        elif task.cancelled():
            outcomes[role] = "cancelled"
        elif (error := task.exception()) is None:
            # A sender can consume its transport error when a concurrent close wins.
            outcomes[role] = (
                f"error:{last_send_error_type}"
                if role == "sender" and last_send_error_type is not None
                else "completed"
            )
        else:
            outcomes[role] = f"error:{type(error).__name__[:64]}"
            if role == "receive" and isinstance(error, WebSocketDisconnect):
                code = error.code
                if type(code) is int and 1000 <= code <= 4999:
                    receive_close_code = code
    return (json.dumps(outcomes, sort_keys=True) if outcomes else None, receive_close_code)


def _is_loopback_websocket_client(ws: WebSocket) -> bool:
    """Return whether the WebSocket peer is a loopback client.

    Local ``omnigent server`` starts an unauthenticated runner that
    connects over loopback. Remote ``run --server`` runners reach
    shared App servers through the auth proxy and must present the
    tunnel binding token.

    :param ws: Incoming WebSocket connection.
    :returns: ``True`` when the peer host is loopback, otherwise
        ``False``.
    """
    if ws.client is None:
        return False
    host = ws.client.host
    if host == "localhost":
        return True
    try:
        addr = ip_address(host)
    except ValueError:
        return False
    mapped_ipv4 = getattr(addr, "ipv4_mapped", None)
    return addr.is_loopback or (mapped_ipv4 is not None and mapped_ipv4.is_loopback)


def _resolve_tunnel_owner(
    ws: WebSocket,
    *,
    auth_provider: AuthProvider | None,
    is_loopback: bool,
) -> str | None:
    """Resolve the owner identity for a runner tunnel handshake.

    Reads the authenticated identity from the WebSocket handshake
    (headers / cookies, available before ``accept()``) and applies the
    single-user loopback remap. The caller is responsible for failing
    closed when this returns ``None`` while ``auth_provider`` is set —
    that combination means auth is enabled but the non-loopback peer did
    not authenticate.

    :param ws: Incoming WebSocket connection whose handshake carries
        the caller's credentials.
    :param auth_provider: Active auth provider, or ``None`` for a
        single-user / no-auth deployment.
    :param is_loopback: Whether the peer is a loopback client, e.g.
        the unauthenticated local runner started by ``omnigent server``.
    :returns: The owner user id, e.g. ``"alice@example.com"``;
        :data:`RESERVED_USER_LOCAL` for an unauthenticated loopback
        peer; or ``None`` when auth is enabled and a non-loopback peer
        presented no identity (auth failure — caller must reject) or
        when no auth provider is configured (single-user mode).
    """
    owner: str | None = None
    if auth_provider is not None:
        owner = auth_provider.get_user_id(ws)
    if owner is None and is_loopback:
        # Local runner: assign the single-user identity so ownership
        # checks work uniformly in single-user mode.
        owner = RESERVED_USER_LOCAL
    return owner


def _expected_runner_id_from_headers(
    headers: Mapping[str, str],
    *,
    allowed_tunnel_tokens: frozenset[str] | None = None,
) -> str | None:
    """Return the runner id authorized by WebSocket tunnel headers.

    Servers with an allow-list require the token to be present in that
    allow-list and may use stable runner ids. Servers without an
    allow-list accept token-bound runner ids, while loopback clients
    may omit the token for legacy local development flows.

    :param headers: WebSocket handshake headers.
    :param allowed_tunnel_tokens: Optional set of accepted binding
        tokens, e.g. ``frozenset({"uA6Zz..."})``.
    :returns: Expected token-bound runner id, or ``None`` when the
        token directly authorizes the path runner id.
    :raises ValueError: If the tunnel token header is missing when
        required, present but empty, or not authorized.
    """
    token = headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
    if token is None:
        if allowed_tunnel_tokens is not None:
            raise ValueError("runner tunnel token is required")
        return None
    stripped = token.strip()
    if not stripped:
        raise ValueError("runner tunnel token must not be empty")
    if allowed_tunnel_tokens is not None:
        if stripped not in allowed_tunnel_tokens:
            raise ValueError("runner tunnel token is not authorized")
        return None
    return token_bound_runner_id(stripped)


def create_runner_tunnel_router(
    registry: TunnelRegistry,
    *,
    allowed_tunnel_tokens: frozenset[str] | None = None,
    on_runner_disconnect: Callable[[str, RunnerSession], Awaitable[None]] | None = None,
    on_runner_connect: Callable[[str, RunnerSession], Awaitable[None]] | None = None,
    auth_provider: AuthProvider | None = None,
    runner_exit_reports: RunnerExitReports | None = None,
    resolve_managed_runner_owner: Callable[[str], str | None] | None = None,
    admit_managed_runner: Callable[[str], bool] | None = None,
    mint_managed_runner_token: Callable[[str, int], str | None] | None = None,
) -> APIRouter:
    """Build the router hosting the ``/runners/{id}/tunnel`` WS endpoint.

    The router is intended to be mounted with ``prefix="/v1"`` (see
    ``server/app.py``) so the final path is ``/v1/runners/{id}/tunnel``.

    :param registry: The server's :class:`TunnelRegistry` instance.
        Shared with the :class:`WSTunnelTransport` that routes
        requests through registered runners.
    :param allowed_tunnel_tokens: Optional set of accepted binding
        tokens, e.g. ``frozenset({"uA6Zz..."})``. ``None`` keeps
        shared remote-server behavior by accepting any token-bound
        runner id.
    :param on_runner_disconnect: Optional async callback fired when
        a runner's tunnel closes. Receives the ``runner_id`` and connection. Used
        by the sessions module to mark sessions ``runner_offline``.
    :param on_runner_connect: Optional async callback fired when a
        runner tunnel is established. Receives the ``runner_id`` and connection.
        Used to re-assign sessions on runner reconnect.
    :param admit_managed_runner: Optional binding-token admission check before
        registration, used by sandbox profiles to fence stale-runner replacement.
    :param auth_provider: Optional auth provider for user identity
        extraction. When set, runner listing is scoped to the
        caller's own runners and tunnel registration records
        the authenticated owner.
    :param runner_exit_reports: Exit reports recorded by the host
        tunnel (``host.runner_exited``). When set, the status
        endpoint includes the failure cause for a runner that died
        before (or after) connecting, so waiting clients fail fast
        instead of polling to a timeout. ``None`` (e.g. minimal test
        wiring, or a server without host support) omits the field.
    :param resolve_managed_runner_owner: Optional ``runner_id -> owner``
        resolver for host-launched and managed-sandbox runners. A delegated
        runner authenticates with a binding token (not a user session), so
        ``auth_provider.get_user_id`` cannot resolve it;
        this looks up the owner the server recorded for the runner at
        launch (the conversation bound to ``runner_id``) — the
        runner-side analog of the host tunnel's ``resolve_launch_token``.
        ``None`` disables the lookup (an unauthenticated non-loopback
        peer is then rejected, the prior behavior).
    :param mint_managed_runner_token: Accounts-mode issuer that validates the
        saved runner authority and mints under the account lock.
    :returns: A FastAPI router with the tunnel endpoint.
    """
    router = APIRouter()

    def _get_user_id_from_request(request: Request) -> str | None:
        """Extract user identity from an HTTP request, 401 if rejected.

        Delegates to :func:`require_user`: when an auth provider is
        configured, an unauthenticated request raises 401 instead of
        resolving to ``None`` — a ``None`` user would skip the
        ownership scoping below and expose every runner. ``None`` is
        returned only when auth is disabled entirely.

        :param request: The incoming FastAPI request.
        :returns: User ID string, or ``None`` if no auth provider.
        :raises OmnigentError: 401 when the provider rejects the
            request.
        """
        return require_user(request, auth_provider)

    @router.get("/runners")
    async def list_runners(request: Request) -> dict[str, list[dict[str, object]]]:
        """
        Return currently online runners owned by the requesting user.

        When auth is active, only runners whose tunnel was
        established by the same user are returned. Without auth,
        all online runners are listed (single-user / dev mode).

        :param request: The incoming FastAPI request (for auth).
        :returns: A ``{"data": [...]}`` list with runner ids and
            advertised harnesses.
        """
        user_id = _get_user_id_from_request(request)
        data: list[dict[str, object]] = []
        for runner_id in registry.online_runner_ids():
            session = registry.get(runner_id)
            if session is None:
                continue
            # Scope listing to the caller's own runners, in the caller's workspace.
            owner = registry.visible_owner(session, user_id)
            if user_id is not None and owner is not None and owner != user_id:
                continue
            data.append(
                {
                    "runner_id": runner_id,
                    "online": True,
                    "harnesses": list(session.hello.harnesses),
                }
            )
        return {"data": data}

    @router.get("/runners/{runner_id}/status")
    async def runner_status(request: Request, runner_id: str) -> dict[str, str | bool]:
        """Return whether a runner currently has an open tunnel.

        When auth is active, a runner owned by a different user
        appears as offline to prevent enumeration.

        :param request: The incoming FastAPI request (for auth).
        :param runner_id: Stable runner id, e.g.
            ``"runner_0123456789abcdef"``.
        :returns: A JSON object with ``runner_id`` and ``online``.
        """
        user_id = _get_user_id_from_request(request)
        session = registry.get(runner_id)
        online = session is not None
        # Hide runners owned by other users, or registered in another workspace.
        owner = registry.visible_owner(session, user_id) if session is not None else None
        if session is not None and user_id is not None and owner is not None and owner != user_id:
            online = False
        add_audit_attrs(runner_id=runner_id, runner_online=online)
        result: dict[str, str | bool] = {"runner_id": runner_id, "online": online}
        if not online and runner_exit_reports is not None:
            # Host-daemon report that the runner process died (exit code
            # + log tail). Owner- and workspace-scoped inside get_visible, so
            # other users' runners reveal nothing (same W6-2 posture as above).
            error = runner_exit_reports.get_visible(runner_id, user_id)
            if error is not None:
                result["error"] = error
        return result

    @router.post("/runners/{runner_id}/token")
    async def mint_runner_owner_token(request: Request, runner_id: str) -> dict[str, str | int]:
        """Mint a short-lived owner bearer for a delegated runner.

        A host-launched or managed-sandbox runner does not inherit the host
        user's credential; it presents its server-minted tunnel binding token
        (``X-Omnigent-Runner-Tunnel-Token``) and the server returns a
        short-lived owner JWT the runner then uses on its HTTP callbacks
        (which gate on ``require_user``). This is the HTTP analog of the
        runner tunnel's binding-token handshake: the same SHA-256 gate
        (``token_bound_runner_id(token) == runner_id``) and the same
        owner resolution (``resolve_managed_runner_owner``), minting a
        bearer instead of registering a tunnel.

        The binding-token match is required unconditionally — the
        allow-list shortcut honored on some other runner-token checks is
        deliberately NOT accepted here, because this endpoint issues a
        full owner credential and delegated runners are token-bound.

        :param request: The incoming FastAPI request (carries the binding
            token header).
        :param runner_id: Token-bound runner id from the path.
        :returns: ``{"token": <jwt>, "expires_at": <epoch seconds>}``.
        :raises OmnigentError: 401 when the binding token is absent,
            doesn't match ``runner_id``, or resolves to no managed-launch
            owner; 400 when the active auth mode can't mint server-side
            (header/proxy, or no auth provider).
        """
        if auth_provider is None:
            # No auth configured: the runner authenticates by binding
            # token alone and needs no bearer — minting is meaningless.
            raise OmnigentError(
                "runner token minting requires an auth provider",
                code=ErrorCode.INVALID_INPUT,
            )
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        if not token or token_bound_runner_id(token) != runner_id:
            raise OmnigentError("unauthenticated", code=ErrorCode.UNAUTHORIZED)
        if mint_managed_runner_token is not None:
            bearer = await asyncio.to_thread(
                mint_managed_runner_token, runner_id, _MANAGED_RUNNER_TOKEN_TTL_S
            )
            if bearer is None:
                raise OmnigentError("unauthenticated", code=ErrorCode.UNAUTHORIZED)
        else:
            owner: str | None = None
            if resolve_managed_runner_owner is not None:
                owner = await asyncio.to_thread(resolve_managed_runner_owner, runner_id)
            if owner is None:
                raise OmnigentError("unauthenticated", code=ErrorCode.UNAUTHORIZED)
            bearer = auth_provider.mint_runner_token(owner, _MANAGED_RUNNER_TOKEN_TTL_S)
        if bearer is None:
            # oidc/accounts mint; header/proxy mode can't (identity is
            # asserted upstream). Signal clearly rather than 401.
            raise OmnigentError(
                "runner token minting is unsupported in this auth mode",
                code=ErrorCode.INVALID_INPUT,
            )
        return {
            "token": bearer,
            "expires_at": int(time.time()) + _MANAGED_RUNNER_TOKEN_TTL_S,
        }

    @router.websocket("/runners/{runner_id}/tunnel")
    async def tunnel(ws: WebSocket, runner_id: str) -> None:
        """Accept a runner's outbound WebSocket tunnel.

        Protocol:
        1. Validate the tunnel token and resolve the owner from the
           handshake; refuse an unauthenticated non-loopback peer with
           4004 BEFORE accepting the upgrade.
        2. Accept the WS upgrade.
        3. Receive the ``hello`` frame.
        4. Validate ``frame_protocol_version`` (strict-major).
        5. Register in the TunnelRegistry under the resolved owner.
        6. Start a ping loop (keepalive).
        7. Loop receiving frames; route response frames via
           ``registry.route_response_frame()``.
        8. On disconnect: deregister, abort in-flight.
        """
        is_loopback = _is_loopback_websocket_client(ws)
        try:
            expected_runner_id = _expected_runner_id_from_headers(
                ws.headers,
                allowed_tunnel_tokens=allowed_tunnel_tokens,
            )
        except ValueError as exc:
            if not is_loopback:
                await ws.accept()
                await ws.close(
                    code=RUNNER_ID_MISMATCH_CLOSE_CODE,
                    reason=str(exc),
                )
                return
            # Loopback fallback: the token wasn't in the server's
            # allow-list (external ``run --server`` runner). Retry
            # without the allow-list so token-bound ID derivation
            # kicks in instead of rejecting.
            expected_runner_id = _expected_runner_id_from_headers(
                ws.headers,
                allowed_tunnel_tokens=None,
            )
        if expected_runner_id is None and allowed_tunnel_tokens is None and not is_loopback:
            await ws.accept()
            await ws.close(
                code=RUNNER_ID_MISMATCH_CLOSE_CODE,
                reason="runner tunnel token is required",
            )
            return
        if expected_runner_id is not None and runner_id != expected_runner_id:
            await ws.accept()
            await ws.close(
                code=RUNNER_ID_MISMATCH_CLOSE_CODE,
                reason="runner_id does not match tunnel token",
            )
            return

        # Resolve the tunnel owner from the handshake and fail
        # closed for an unauthenticated non-loopback peer BEFORE accepting
        # the upgrade — mirror host_tunnel.py's behavior (no
        # acceptance oracle, no pre-auth protocol I/O). ``get_user_id``
        # reads only the handshake headers/cookies, which Starlette
        # exposes before ``accept()``.
        #
        # The token-binding gate above only proves the peer knows *a*
        # token; in no-allowlist mode (``allowed_tunnel_tokens is None``,
        # the standard deployed posture — see ``cli.py``) any
        # attacker-chosen non-empty token derives a valid runner id and
        # clears that gate. It never establishes a user identity.
        # Registering with ``owner=None`` would then bypass BOTH
        # owner-scoped guards: the listing filter and the
        # session-binding check each skip enforcement when the runner's
        # ``owner is None``, so an owner-less runner becomes visible to —
        # and bindable by — every other tenant.
        tunnel_owner = _resolve_tunnel_owner(
            ws,
            auth_provider=auth_provider,
            is_loopback=is_loopback,
        )
        binding_token_owner = tunnel_owner is None and auth_provider is not None
        if tunnel_owner is None and auth_provider is not None:
            # A server-managed sandbox runner authenticates with a
            # server-minted binding token (the token-binding gate above
            # already proved ``token_bound_runner_id(token) == runner_id``),
            # not a user cookie / Bearer — so ``get_user_id`` returns None
            # here even though the peer is legitimate. Resolve the owner the
            # server recorded for this runner at launch (the conversation
            # bound to ``runner_id``), mirroring the host tunnel's
            # ``resolve_launch_token`` path. Only a peer holding the real
            # 32-byte binding token reaches this branch, so an
            # attacker-chosen token cannot map to a victim's runner_id.
            if resolve_managed_runner_owner is not None:
                tunnel_owner = await asyncio.to_thread(resolve_managed_runner_owner, runner_id)
            if tunnel_owner is None:
                # No managed-launch record either: a genuinely
                # unauthenticated non-loopback peer. Refuse the handshake
                # instead of registering an owner-less runner.
                await ws.close(code=RUNNER_ID_MISMATCH_CLOSE_CODE, reason="unauthenticated")
                return

        # Attribute debug-log records for this tunnel to its owner, as the host
        # tunnel does. The handler task is per-connection, so this cannot bleed
        # across concurrent runners.
        set_current_user_id(tunnel_owner)
        await ws.accept()
        accepted_at = time.monotonic()
        session: RunnerSession | None = None
        ended_by: str | None = None
        peer_close_code: int | None = None
        receive_task: asyncio.Task[None] | None = None
        owned: list[asyncio.Task[None]] = []

        def _connection_attrs() -> _TunnelConnectionAttrs:
            now = time.time()
            diagnostics: TunnelDiagnosticAttrs = (
                session.diagnostics.snapshot() if session is not None else {}
            )
            helper_outcomes, receive_close_code = _tunnel_helper_outcomes(
                owned, last_send_error_type=diagnostics.get("last_send_error_type")
            )
            attrs: _TunnelConnectionAttrs = {
                "runner_id": runner_id,
                "ended_by": ended_by,
                "connection_id": session.hello.connection_id if session is not None else None,
                "connection_age_s": (
                    round(now - session.connected_at, 3) if session is not None else None
                ),
                "last_frame_age_s": (
                    round(time.monotonic() - session.last_frame_monotonic, 3)
                    if session is not None
                    else None
                ),
                "helper_outcomes": helper_outcomes,
                "receive_close_code": receive_close_code,
                "asgi_client_state": ws.client_state.name,
                "asgi_application_state": ws.application_state.name,
            }
            return {**attrs, **diagnostics}

        def _report_diagnostics() -> None:
            _logger.warning(
                "Runner %s tunnel scheduling or send delay",
                runner_id,
                extra=debug_event("runner_tunnel_health", **_connection_attrs()),
            )

        try:
            # 3. Receive hello frame.
            raw = await receive_tunnel_hello(ws, peer_kind="runner", peer_id=runner_id)
            if raw is None:
                return
            hello_received_at = time.monotonic()
            frame = decode_frame(raw)
            if not isinstance(frame, HelloFrame):
                await ws.close(code=4001, reason="expected hello frame")
                return

            # 4. Version-skew check (strict-major).
            remote_major = frame.frame_protocol_version
            if remote_major != SUPPORTED_FRAME_PROTOCOL_MAJOR:
                await ws.close(
                    code=4002,
                    reason=(
                        f"frame_protocol_version mismatch: "
                        f"server supports {SUPPORTED_FRAME_PROTOCOL_MAJOR}, "
                        f"runner sent {remote_major}"
                    ),
                )
                return

            # 5. Register — the authenticated tunnel owner was resolved
            #    (and an unauthenticated non-loopback peer already
            #    rejected) before ``accept()`` above, so runner-binding
            #    checks can enforce ownership.
            if (
                binding_token_owner
                and admit_managed_runner is not None
                and not await asyncio.to_thread(admit_managed_runner, runner_id)
            ):
                await ws.close(code=4004, reason="runner binding was replaced")
                return
            # Durable before the tunnel takes work, so another replica cannot settle
            # this runner's running sessions as orphaned once it is accepted here.
            await session_live_state.stamp_runner_liveness(runner_id)
            # Record the workspace so owner checks compare it too, and refuse to replace a
            # live runner registered in another workspace.
            workspace_id = caller_workspace_id()
            existing = registry.get(runner_id)
            if (
                existing is not None
                and existing.workspace_id is not None
                and workspace_id is not None
                and existing.workspace_id != workspace_id
            ):
                if runner_workspace_scope_enforced():
                    await ws.close(code=4004, reason="runner binding was replaced")
                    return
                warn_workspace_mismatch(
                    "Runner %s registered in workspace %s is being replaced from workspace %s; "
                    "OMNIGENT_RUNNER_WORKSPACE_SCOPE is not enforced",
                    runner_id,
                    existing.workspace_id,
                    workspace_id,
                )
            session = registry.register(
                runner_id, ws, frame, owner=tunnel_owner, workspace_id=workspace_id
            )
            ping_interval_s = _ping_interval_s(ws)
            session.diagnostics.settings.update(
                tunnel_side="server",
                app_ping_interval_s=ping_interval_s,
                app_silence_timeout_s=ping_interval_s * _ping_miss_threshold(ws),
                protocol_keepalive_source="unavailable_from_asgi",
            )
            session.diagnostics.frame_received()
            # Splits the time since accept: waiting on the runner, then registering it here.
            hello_wait_ms = round((hello_received_at - accepted_at) * 1000)
            registration_ms = round((time.monotonic() - hello_received_at) * 1000)
            _logger.info(
                "Runner %s connected (version=%s, harnesses=%s, process_age_ms=%s, "
                "hello_wait_ms=%s, registration_ms=%s)",
                runner_id,
                frame.runner_version,
                frame.harnesses,
                frame.process_age_ms,
                hello_wait_ms,
                registration_ms,
                extra=debug_event(
                    "runner_tunnel",
                    phase="connected",
                    runner_id=runner_id,
                    version=frame.runner_version,
                    process_age_ms=frame.process_age_ms,
                    hello_wait_ms=hello_wait_ms,
                    registration_ms=registration_ms,
                    connection_id=frame.connection_id,
                    **session.diagnostics.snapshot(),
                ),
            )

            async with session.diagnostics.monitoring(
                _report_diagnostics, connection_id=frame.connection_id
            ):
                # 6. Start tunnel helper tasks. The sender task is the
                # only code path that writes to the Starlette WebSocket;
                # request-side callers enqueue frames through the registry.
                # These start BEFORE ``on_runner_connect`` fires so the
                # hook can perform real tunnel I/O — without the sender
                # loop running, any ``WSTunnelTransport``-backed request
                # the hook makes would deadlock on its response future.
                sender_task = asyncio.create_task(
                    _sender_loop(ws, session),
                    name=f"tunnel-sender:{runner_id}",
                )
                ping_task = asyncio.create_task(
                    _ping_loop(ws, session, runner_id, registry),
                    name=f"tunnel-ping:{runner_id}",
                )
                keepalive_task = asyncio.create_task(
                    _keepalive_loop(runner_id),
                    name=f"tunnel-keepalive:{runner_id}",
                )
                receive_task = asyncio.create_task(
                    _receive_loop(ws, session, runner_id, registry),
                    name=f"tunnel-receive:{runner_id}",
                )

                owned.extend((sender_task, ping_task, keepalive_task, receive_task))

                if EVENT_INGEST_CAPABILITY in frame.capabilities and callable(
                    getattr(ws.app.state, "runner_event_ingest", None)
                ):
                    await registry.send_text(session, encode_frame(EventReadyFrame()))

                if on_runner_connect is not None:
                    owned.append(
                        asyncio.create_task(
                            _run_connect_hook(on_runner_connect, session),
                            name=f"tunnel-recovery:{runner_id}",
                        )
                    )

                done, _pending = await asyncio.wait(
                    {sender_task, ping_task, receive_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # Every helper that had finished, by role: a server-declared
                # ping timeout may or may not already carry the peer's close.
                ended_by = ",".join(sorted(t.get_name().split(":", 1)[0] for t in done))
                for task in done:
                    task_name = task.get_name()
                    if task.cancelled():
                        _logger.warning(
                            "Tunnel helper task cancelled for runner %s: %s",
                            runner_id,
                            task_name,
                        )
                        continue
                    task_error = task.exception()
                    if task_error is None:
                        _logger.warning(
                            "Tunnel helper task ended for runner %s: %s",
                            runner_id,
                            task_name,
                        )
                        continue
                    if isinstance(task_error, WebSocketDisconnect):
                        shutdown_state.note_tunnel_close_code(getattr(task_error, "code", None))
                        _logger.warning(
                            "Tunnel helper task disconnected for runner %s: %s "
                            "(code=%s, reason=%r)",
                            runner_id,
                            task_name,
                            getattr(task_error, "code", None),
                            getattr(task_error, "reason", None),
                        )
                    else:
                        _logger.warning(
                            "Tunnel helper task failed for runner %s: %s",
                            runner_id,
                            task_name,
                            exc_info=(
                                type(task_error),
                                task_error,
                                task_error.__traceback__,
                            ),
                        )
                    raise task_error
                # Server-initiated closes may end a helper without a peer reply.
                # Emit the same event shape as the WebSocketDisconnect path.
                _logger.info(
                    "Runner %s tunnel closed (%s ended; code=%s, reason=%r)",
                    runner_id,
                    ended_by,
                    session.close_code,
                    session.close_reason,
                    extra=debug_event(
                        "runner_tunnel",
                        phase="disconnected",
                        code=session.close_code,
                        reason=session.close_reason,
                        **_connection_attrs(),
                    ),
                )

        except WebSocketDisconnect as exc:
            shutdown_state.note_tunnel_close_code(getattr(exc, "code", None))
            if session is not None:
                session.peer_close_reason = getattr(exc, "reason", None) or None
            close_code = getattr(exc, "code", None)
            peer_close_code = close_code
            # A normal or going-away close (idle shutdown, host restart) is expected.
            _logger.log(
                logging.INFO if close_code in _CLEAN_CLOSE_CODES else logging.WARNING,
                "Runner %s websocket disconnected (code=%s, reason=%r)",
                runner_id,
                getattr(exc, "code", None),
                getattr(exc, "reason", None),
                extra=debug_event(
                    "runner_tunnel",
                    phase="disconnected",
                    code=getattr(exc, "code", None),
                    reason=getattr(exc, "reason", None),
                    **_connection_attrs(),
                ),
            )
        except Exception:
            _logger.exception(
                "Tunnel error for runner %s",
                runner_id,
                extra=debug_event("runner_tunnel", phase="error", **_connection_attrs()),
            )
        finally:
            ended_at = time.time()
            for task in owned:
                task.cancel()
            await asyncio.gather(*owned, return_exceptions=True)
            if session is not None:
                # A sender failure can win exception handling while receive has the
                # actual peer close. Preserve it for lifecycle reconciliation.
                if receive_task is not None and not receive_task.cancelled():
                    receive_error = receive_task.exception()
                    if isinstance(receive_error, WebSocketDisconnect):
                        peer_close_code = receive_error.code
                        session.peer_close_reason = receive_error.reason or None
                        shutdown_state.note_tunnel_close_code(peer_close_code)
                # Snapshot before deregister records its own cleanup close on the session.
                session.ended = TunnelEnd(
                    at=ended_at,
                    peer_code=peer_close_code,
                    peer_reason=session.peer_close_reason,
                    server_code=session.close_code,
                )
                registry.deregister(runner_id, session, retire=False)
                if on_runner_disconnect is not None:
                    try:
                        await on_runner_disconnect(runner_id, session)
                    except Exception:
                        _logger.exception("on_runner_disconnect callback failed for %s", runner_id)

    return router


async def _run_connect_hook(
    hook: Callable[[str, RunnerSession], Awaitable[None]], session: RunnerSession
) -> None:
    """Recover for the connection's lifetime, warning without cancelling slow work."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    runner_id = session.runner_id
    attrs = {"runner_id": runner_id, "connection_id": session.hello.connection_id}
    slow = loop.call_later(
        _RUNNER_RECOVERY_SLOW_SEC,
        lambda: _logger.warning(
            "Runner recovery still running for %s after %ss",
            runner_id,
            _RUNNER_RECOVERY_SLOW_SEC,
            extra=debug_event("runner_recovery", outcome="slow", **attrs),
        ),
    )
    outcome = "completed"
    try:
        await hook(runner_id, session)
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception:
        outcome = "failed"
        _logger.exception("on_runner_connect callback failed for %s", runner_id)
    finally:
        slow.cancel()
        _logger.info(
            "Runner recovery %s for %s after %.1fs",
            outcome,
            runner_id,
            loop.time() - started,
            extra=debug_event(
                "runner_recovery", outcome=outcome, duration_s=loop.time() - started, **attrs
            ),
        )


async def _sender_loop(ws: WebSocket, session: RunnerSession) -> None:
    """Send queued frames on the WebSocket owner loop.

    :param ws: Accepted Starlette WebSocket.
    :param session: Current runner session whose queue this task
        drains.
    :returns: None when the session is retired, or when the socket was
        closed by another task (ping timeout, retire) while a send
        raced it.
    """
    while True:
        frame = await session.outbound_queue.get()
        if frame is None:
            return
        session.diagnostics.dequeued(frame)
        data = frame.data
        if not data:
            # Its request closed before it was written, as an abandoned upload's does.
            continue
        try:
            if isinstance(data, PendingBodyChunk):
                await session.diagnostics.send(ws.send_bytes, data.encode())
                # A body chunk: compressing it takes the loop briefly, so let other
                # work run before the next one rather than send a large body at once.
                await asyncio.sleep(0)
            else:
                await session.diagnostics.send(ws.send_text, data, app_ping_ts=frame.app_ping_ts)
        except RuntimeError:
            if WebSocketState.DISCONNECTED in (ws.application_state, ws.client_state):
                # A local close (ping timeout, retire) or the peer's close won the
                # race; the receive helper or closer reports the disconnect.
                _logger.debug("Runner %s send raced a concurrent close", session.runner_id)
                return
            raise


async def _receive_tunnel_text(ws: WebSocket, runner_id: str) -> str | None:
    """Receive one tunnel text message.

    :param ws: Accepted Starlette WebSocket.
    :param runner_id: Runner id for logging, e.g.
        ``"runner_0123456789abcdef"``.
    :returns: Text payload, or ``None`` for a non-text frame.
    :raises WebSocketDisconnect: If the client disconnected.
    """
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(
            code=message.get("code", 1000),
            reason=message.get("reason"),
        )
    raw = message.get("text")
    if not isinstance(raw, str):
        _logger.warning("Runner %s sent non-text tunnel frame; dropping", runner_id)
        return None
    return raw


async def _receive_loop(
    ws: WebSocket,
    session: RunnerSession,
    runner_id: str,
    registry: TunnelRegistry,
) -> None:
    """Receive runner frames and route response frames.

    Malformed frames (bad JSON, unknown ``kind``, missing required
    fields, binary payloads) are logged and skipped.

    :param ws: Accepted Starlette WebSocket.
    :param session: Session-generation guard for incoming frames.
    :param runner_id: Runner id for logging and registry lookup,
        e.g. ``"runner_0123456789abcdef"``.
    :param registry: Tunnel registry shared with the transport.
    :returns: None when the WebSocket disconnects or the session is
        no longer current.
    """
    ingest = cast(
        "Callable[..., Awaitable[EventAckFrame]] | None",
        getattr(ws.app.state, "runner_event_ingest", None),
    )
    slots = getattr(ws.app.state, "runner_event_ingest_slots", None)
    if slots is None:
        slots = asyncio.Semaphore(16)
        ws.app.state.runner_event_ingest_slots = slots
    runner_active = getattr(ws.app.state, "runner_event_ingest_active_counts", None)
    if runner_active is None:
        runner_active = {}
        ws.app.state.runner_event_ingest_active_counts = runner_active
    session_locks = getattr(ws.app.state, "runner_event_ingest_locks", None)
    if session_locks is None:
        session_locks = weakref.WeakValueDictionary()
        ws.app.state.runner_event_ingest_locks = session_locks
    active: set[asyncio.Task[None]] = set()

    def finished(task: asyncio.Task[None]) -> None:
        # Capacity belongs to the admitted task, even if it was cancelled
        # before its coroutine began. Keep counts across tunnel generations.
        slots.release()
        count = runner_active[runner_id] - 1
        if count:
            runner_active[runner_id] = count
        else:
            runner_active.pop(runner_id)
        active.discard(task)

    async def process(batch: EventBatchFrame) -> None:
        try:
            if registry.get(runner_id) is not session or not callable(ingest):
                return
            # A malicious/buggy runner may send multiple frames for the same
            # session despite the client-side FIFO. Preserve apply order here.
            async with session_locks.setdefault(batch.session_id, asyncio.Lock()):
                if registry.get(runner_id) is not session:
                    return
                ack = await ingest(
                    app=ws.app,
                    headers=ws.headers,
                    owner=session.owner,
                    runner_id=runner_id,
                    batch=batch,
                )
        except Exception as exc:
            _logger.exception(
                "Runner %s event ingestion failed",
                runner_id,
                extra=debug_event(
                    "runner_event_ingest_failed",
                    session_id=batch.session_id,
                    runner_id=runner_id,
                    connection_id=session.hello.connection_id,
                    batch_id=batch.id,
                    batch_size=len(batch.events),
                    failure_stage="dispatch",
                    error_type=type(exc).__name__,
                    retryable=True,
                ),
            )
            ack = EventAckFrame(batch.id, 0, "ingest failed", retryable=True)
        if registry.get(runner_id) is session:
            # A replacement tunnel can register between the check and enqueue.
            with contextlib.suppress(ConnectionError):
                await registry.send_text(session, encode_frame(ack))

    try:
        while True:
            raw = await _receive_tunnel_text(ws, runner_id)
            if not registry.mark_frame_seen(session):
                return
            session.diagnostics.frame_received()
            if raw is None:
                continue
            try:
                resp_frame = decode_frame(raw)
            except ValueError as exc:
                _logger.warning(
                    "Runner %s sent malformed tunnel frame; dropping: %s",
                    runner_id,
                    exc,
                )
                continue
            if isinstance(resp_frame, EventBatchFrame):
                if EVENT_INGEST_CAPABILITY not in session.hello.capabilities or not callable(
                    ingest
                ):
                    continue
                if slots.locked() or runner_active.get(runner_id, 0) >= 2:
                    await registry.send_text(
                        session,
                        encode_frame(EventAckFrame(resp_frame.id, 0, "busy", retryable=True)),
                    )
                    continue
                await slots.acquire()
                runner_active[runner_id] = runner_active.get(runner_id, 0) + 1
                task = asyncio.create_task(process(resp_frame))
                active.add(task)
                task.add_done_callback(finished)
                continue
            if isinstance(resp_frame, PongFrame):
                session.diagnostics.app_pong_received(resp_frame.ts)
                # Any frame (including pong) renews the tunnel's liveness.
                _logger.debug(
                    "runner %s tunnel keepalive: pong rtt=%dms",
                    runner_id,
                    int(time.time() * 1000) - resp_frame.ts,
                )
                # Gates managed-sandbox refreshes on the runner's own report.
                managed_host_keepalive.record_pong(runner_id, resp_frame.keep_warm)
                continue
            if isinstance(resp_frame, (WSFrame, WSCloseFrame)):
                registry.route_ws_inbound(runner_id, resp_frame, session=session)
                continue
            # Route response.* frames to the reassembly queue.
            registry.route_response_frame(runner_id, resp_frame, session=session)
    finally:
        # Cancelling a to_thread await cannot stop its DB call.
        if active:
            _logger.debug(
                "Runner %s disconnected with %d accepted event batches", runner_id, len(active)
            )


async def _keepalive_loop(runner_id: str) -> None:
    """Refresh the managed sandbox behind *runner_id* on its own cadence.

    Separate from :func:`_ping_loop` (fixed ``PING_INTERVAL_S``) so a deployment
    can refresh a managed sandbox faster than the 30s liveness ping (which is
    what lets the sandbox's shutdown window be short) or slower to save calls.
    Ticks at once, then every :func:`managed_host_keepalive.keepalive_interval_s`;
    :func:`managed_host_keepalive.touch` refreshes only once the runner's pongs
    allow it (see :func:`managed_host_keepalive.record_pong`). A pong that makes
    a refresh due wakes the loop early; a refresh it makes restarts the
    schedule, so the next one is still a full interval later. Best-effort:
    ``touch`` swallows its own errors and no-ops when the host has no extendable
    sandbox, so this loop only ever ends when it is cancelled at tunnel teardown.

    :param runner_id: Runner whose bound sandbox to keep warm.
    :returns: None (runs until cancelled).
    """
    report = managed_host_keepalive.open_report(runner_id)
    loop = asyncio.get_running_loop()
    try:
        while True:
            _touch_keepalive(runner_id)
            deadline = loop.time() + managed_host_keepalive.keepalive_interval_s(runner_id)
            while (remaining := deadline - loop.time()) > 0:
                try:
                    await asyncio.wait_for(report.wake.wait(), remaining)
                except TimeoutError:
                    break
                report.wake.clear()
                if _touch_keepalive(runner_id):
                    deadline = loop.time() + managed_host_keepalive.keepalive_interval_s(runner_id)
    finally:
        managed_host_keepalive.close_report(runner_id, report)


def _touch_keepalive(runner_id: str) -> bool:
    """Call :func:`managed_host_keepalive.touch`, never raising.

    :param runner_id: Runner whose bound sandbox to keep warm.
    :returns: Whether a refresh was submitted.
    """
    try:
        return managed_host_keepalive.touch(runner_id)
    except Exception:
        # touch is already fail-safe, but a bug here must not silently stop
        # refreshes for the tunnel's remaining life.
        _logger.exception("managed keepalive touch failed for runner %s", runner_id)
        return False


def _receive_progress(ws: WebSocket) -> Callable[[], float] | None:
    if not fast_runner_liveness_enabled():
        return None
    progress = (ws.scope.get("extensions") or {}).get(RECEIVE_PROGRESS_EXTENSION)
    return progress.get("last_received_at") if isinstance(progress, dict) else None


def _ping_interval_s(ws: WebSocket) -> float:
    return PING_INTERVAL_S if _receive_progress(ws) is None else BYTE_PROGRESS_PING_INTERVAL_S


def _ping_miss_threshold(ws: WebSocket) -> int:
    if _receive_progress(ws) is None:
        return PING_MISS_THRESHOLD
    return BYTE_PROGRESS_PING_MISS_THRESHOLD


async def _sleep_reports_stall(seconds: float) -> bool:
    started = time.monotonic()
    await asyncio.sleep(seconds)
    return time.monotonic() - started > seconds + _LOOP_STALL_TOLERANCE_S


async def _ping_loop(
    ws: WebSocket,
    session: RunnerSession,
    runner_id: str,
    registry: TunnelRegistry,
) -> None:
    """Send pings every PING_INTERVAL_S; declare dead after misses.

    With managed sandboxes configured the first ping goes out at once: its pong
    carries the runner's first keep-warm report, which the keepalive waits for
    before refreshing, and a short sandbox window cannot wait 30s for it.

    Each tick that the runner is still alive also re-stamps
    ``runner_last_seen`` (``session_live_state.touch_runner_liveness``)
    so replicas that don't hold this tunnel keep deriving
    ``runner_online`` from a fresh row instead of their own empty
    registry. This runs from the per-connection ping loop — inside the
    tunnel handler's ``workspace_scope`` — rather than a central lifespan
    sweep, which would run context-free (default workspace) over a
    workspace-blind registry and stamp no rows on a multi-tenant replica.
    Mirrors the host tunnel's ``host_store.heartbeat`` refresh.

    :param ws: Accepted Starlette WebSocket used only for timeout
        close.
    :param session: Session-generation guard for the ping loop.
    :param runner_id: Runner id for logging and registry lookup,
        e.g. ``"runner_0123456789abcdef"``.
    :param registry: Tunnel registry shared with the transport.
    :returns: None when the session goes stale or the runner is
        declared dead.
    """
    last_received_at = _receive_progress(ws)
    interval_s = _ping_interval_s(ws)
    last_liveness_touch = -math.inf
    stalled = False
    if last_received_at is None and not managed_host_keepalive.is_enabled():
        stalled = await _sleep_reports_stall(interval_s)
    while True:
        last_received_at = _receive_progress(ws)
        interval_s = _ping_interval_s(ws)
        miss_threshold = _ping_miss_threshold(ws)
        # Check if any frame arrived recently (not just pongs).
        elapsed = registry.seconds_since_last_frame(session)
        if elapsed is None:
            return
        if last_received_at is not None:
            elapsed = min(elapsed, time.monotonic() - last_received_at())
        if not stalled and elapsed > interval_s * miss_threshold:
            # Runner tunnel went silent past the liveness window. A sleeping or
            # offline machine is the usual peer cause and reconnects on its own;
            # whether a turn was lost is logged per session by the disconnect
            # decision. A stall of this server's own loop is a server fault.
            diagnostics = session.diagnostics.snapshot()
            source = silence_source(elapsed, diagnostics)
            local_stall = source == "local_event_loop"
            _logger.log(
                logging.WARNING if local_stall else logging.INFO,
                "Runner %s missed %d ping intervals (%.0fs since last frame); declaring dead",
                runner_id,
                miss_threshold,
                elapsed,
                extra=debug_event(
                    "runner_ping_timeout",
                    runner_id=runner_id,
                    connection_id=session.hello.connection_id,
                    connection_age_s=round(time.time() - session.connected_at, 3),
                    silent_s=round(elapsed, 3),
                    silence_source=source,
                    error_category=(
                        ErrorCategory.SERVER.value if local_stall else ErrorCategory.RUNNER.value
                    ),
                    error_impact=ErrorImpact.TRANSIENT.value,
                    error_phase=ErrorPhase.UNKNOWN.value,
                    **diagnostics,
                ),
            )
            registry.record_close(session, code=4003, reason="ping timeout")
            close = asyncio.ensure_future(ws.close(code=4003, reason="ping timeout"))

            def _log_close_error(task: asyncio.Future[None]) -> None:
                if task.cancelled() or (error := task.exception()) is None:
                    return
                if isinstance(error, RuntimeError):
                    _logger.debug(
                        "Runner %s websocket already closed during ping timeout", runner_id
                    )
                else:
                    _logger.warning(
                        "Runner %s websocket close failed during ping timeout",
                        runner_id,
                        exc_info=error,
                    )

            close.add_done_callback(_log_close_error)
            await asyncio.wait({close}, timeout=_PING_TIMEOUT_CLOSE_S)
            return
        # Still within the liveness window — refresh the row so the
        # freshness gate keeps the runner in the online set cross-replica.
        # Best-effort and deduplicated inside the chokepoint; the enqueue
        # inherits this handler's workspace scope via copy_context.
        if time.monotonic() - last_liveness_touch >= PING_INTERVAL_S:
            session_live_state.touch_runner_liveness([runner_id])
            last_liveness_touch = time.monotonic()
        try:
            ping_ts = int(time.time() * 1000)
            await registry.send_text(
                session,
                encode_frame(PingFrame(ts=ping_ts, interval_ms=round(interval_s * 1000))),
                app_ping_ts=ping_ts,
            )
        except Exception:  # noqa: BLE001 -- any send failure ends the ping loop cleanly.
            return
        stalled = await _sleep_reports_stall(interval_s)
