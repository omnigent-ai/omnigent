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
import hmac
import json
import logging
import time
import weakref
from collections.abc import Awaitable, Callable, Mapping
from ipaddress import ip_address
from typing import cast

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from omnigent.debug_logging import add_audit_attrs, debug_event, set_current_user_id
from omnigent.errors import ErrorCategory, ErrorCode, ErrorImpact, ErrorPhase, OmnigentError
from omnigent.runner.identity import (
    RUNNER_ID_MISMATCH_REASON,
    RUNNER_NONCE_HEADER,
    RUNNER_SLOT_BUSY_CLOSE_CODE,
    RUNNER_SLOT_BUSY_REASON,
    RUNNER_TUNNEL_TOKEN_HEADER,
    TOKEN_NOT_AUTHORIZED_REASON,
    TOKENLESS_DISABLED_REASON,
    TOKENLESS_LIVE_TOKEN_TUNNEL_REASON,
    TOKENLESS_NOT_LOOPBACK_REASON,
    TOKENLESS_PROXIED_REASON,
    TOKENLESS_TOKEN_BOUND_ID_REASON,
    token_bound_runner_id,
)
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
)
from omnigent.server import managed_host_keepalive, session_live_state, shutdown_state
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.host_registry import RunnerExitReports
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.tunnel_handshake import receive_tunnel_hello

_logger = logging.getLogger(__name__)

SUPPORTED_FRAME_PROTOCOL_MAJOR = 1
PING_INTERVAL_S = 30.0
PING_MISS_THRESHOLD = 3
RUNNER_ID_MISMATCH_CLOSE_CODE = 4004
# Headers a reverse proxy adds mark a request as proxied. Detection is by header
# only: a proxy that adds none of them is not caught.
_FORWARDING_HEADER_NAMES = frozenset({"forwarded", "via", "x-real-ip"})
_RUNNER_RECOVERY_SLOW_SEC = 30.0
# WebSocket close codes a runner sends on purpose: 1000 normal, 1001 going away.
_CLEAN_CLOSE_CODES = frozenset({1000, 1001})

# Lifetime of a managed runner's minted owner bearer (POST
# /v1/runners/{id}/token). Short by design: the runner re-mints on demand
# via its token factory, so a compromised sandbox's credential is usable
# only briefly, while a live session refreshes indefinitely with no cap.
_MANAGED_RUNNER_TOKEN_TTL_S = 1800

# How long a live tunnel may take to answer a ping before a different runner process
# may take its id. Only a pong counts as an answer.
_TAKEOVER_PROBE_TIMEOUT_S = 5.0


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


async def _tunnel_answers_ping(registry: TunnelRegistry, session: RunnerSession) -> bool:
    """Whether the live tunnel answers a ping within the takeover deadline.

    :param registry: The tunnel registry that owns *session*.
    :param session: The tunnel currently holding the runner id.
    :returns: ``True`` when the tunnel sends any frame after the probe, or a pong for this
        probe or a later ping, before the deadline. A keepalive or concurrent probe's pong
        can overwrite this probe's, so an exact timestamp match would misread a live tunnel.
    """
    ping_ts = int(time.time() * 1000)
    probe_started = time.monotonic()
    try:
        await registry.send_text(session, encode_frame(PingFrame(ts=ping_ts)), app_ping_ts=ping_ts)
    except (ConnectionError, RuntimeError):
        return False
    deadline = probe_started + _TAKEOVER_PROBE_TIMEOUT_S
    while time.monotonic() < deadline:
        last_pong_ts = session.last_pong_ts
        if last_pong_ts is not None and last_pong_ts >= ping_ts:
            return True
        if session.last_frame_monotonic > probe_started:
            return True
        await asyncio.sleep(0.05)
    return False


async def _admit_takeover(registry: TunnelRegistry, runner_id: str, hello: HelloFrame) -> bool:
    """Decide whether a new tunnel may take a runner id that already has a live tunnel.

    The same runner process reconnecting (same nonce) replaces at once. A different
    process, or one with no nonce, may take the id only when the live tunnel does not
    answer a ping. A live tunnel that answers keeps the id, and the new one is refused.

    :param registry: The tunnel registry.
    :param runner_id: The runner id the new tunnel claims.
    :param hello: The new tunnel's hello frame.
    :returns: ``True`` when the new tunnel may register.
    """
    existing = registry.get(runner_id)
    if existing is None:
        return True
    if hello.runner_nonce is not None and existing.hello.runner_nonce == hello.runner_nonce:
        return True
    if await _tunnel_answers_ping(registry, existing):
        _logger.warning(
            "Refused a second tunnel for runner %s: the live tunnel answered a ping",
            runner_id,
            extra=debug_event("runner_tunnel_takeover", runner_id=runner_id, outcome="refused"),
        )
        return False
    _logger.warning(
        "Replaced an unanswered tunnel for runner %s with a different runner process",
        runner_id,
        extra=debug_event("runner_tunnel_takeover", runner_id=runner_id, outcome="replaced"),
    )
    return True


async def _mint_allowed_beside_live_tunnel(
    registry: TunnelRegistry, runner_id: str, presented_nonce: str | None
) -> bool:
    """Whether a token mint may proceed, given the runner's live tunnel.

    A mint that carries the live tunnel's process nonce is the runner's own renewal. With
    no live tunnel, or a live one from an older build with no nonce, the mint proceeds as
    before. Otherwise the mint is refused only while the live tunnel answers a ping: a
    copy of the binding token cannot mint beside a running runner, and a silent tunnel
    does not block the real runner's recovery.

    :param registry: The tunnel registry.
    :param runner_id: The token-bound runner id from the path.
    :param presented_nonce: The ``X-Omnigent-Runner-Nonce`` header, or ``None``.
    :returns: ``True`` when the mint may proceed.
    """
    live = registry.get(runner_id)
    if live is None:
        return True
    advertised = live.hello.runner_nonce
    if advertised is None:
        return True
    presented = (presented_nonce or "").strip()
    if presented and hmac.compare_digest(advertised.encode(), presented.encode()):
        return True
    if await _tunnel_answers_ping(registry, live):
        _logger.warning(
            "Refused a runner token mint for runner %s: a live tunnel answers and the mint "
            "carries another process's nonce",
            runner_id,
            extra=debug_event("runner_token_mint", runner_id=runner_id, outcome="refused"),
        )
        return False
    return True


def _is_proxied_request(headers: Mapping[str, str]) -> bool:
    """Whether the handshake carries a proxy's forwarding headers.

    :param headers: WebSocket handshake headers.
    :returns: ``True`` when a forwarding header is present.
    """
    names = {name.lower() for name in headers}
    return any(
        name in _FORWARDING_HEADER_NAMES or name.startswith("x-forwarded-") for name in names
    )


def _tokenless_tunnel_refusal(
    ws: WebSocket,
    runner_id: str,
    *,
    is_loopback: bool,
    allow_tokenless: bool,
    live_session: RunnerSession | None,
) -> str | None:
    """Return why a tunnel without a binding token must be refused, or ``None`` to allow it.

    A tokenless tunnel is accepted only on a server that opted in, from a loopback
    peer, without proxy headers, for a runner id the token would not derive, and
    never over a live tunnel that presented a token.

    :param ws: The WebSocket handshake.
    :param runner_id: The runner id in the path.
    :param is_loopback: Whether the peer is loopback.
    :param allow_tokenless: The server's opt-in.
    :param live_session: The runner's live tunnel, if any.
    :returns: The close reason, or ``None``.
    """
    if not allow_tokenless:
        return TOKENLESS_DISABLED_REASON
    if not is_loopback:
        return TOKENLESS_NOT_LOOPBACK_REASON
    if runner_id.startswith("runner_token_"):
        return TOKENLESS_TOKEN_BOUND_ID_REASON
    if _is_proxied_request(ws.headers):
        return TOKENLESS_PROXIED_REASON
    if live_session is not None and live_session.token_authenticated:
        return TOKENLESS_LIVE_TOKEN_TUNNEL_REASON
    return None


def _expected_runner_id_from_headers(
    headers: Mapping[str, str],
    *,
    allowed_tunnel_runner_ids: frozenset[str] | None = None,
) -> str | None:
    """Return the runner id authorized by WebSocket tunnel headers.

    The token must derive an id on the allow-list when one is configured.
    Otherwise the token binds its own id. Tokenless tunnels are decided by
    :func:`_tokenless_tunnel_refusal`, not here.

    :param headers: WebSocket handshake headers.
    :param allowed_tunnel_runner_ids: Optional set of token-derived runner ids
        the server accepts, e.g. ``frozenset({"runner_token_..."})``.
    :returns: The runner id the token binds, e.g. ``"runner_token_..."``. The
        path runner id must equal it.
    :raises ValueError: If the tunnel token header is missing when
        required, present but empty, or not authorized.
    """
    token = headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
    if token is None:
        if allowed_tunnel_runner_ids is not None:
            raise ValueError("runner tunnel token is required")
        return None
    stripped = token.strip()
    if not stripped:
        raise ValueError("runner tunnel token must not be empty")
    bound_runner_id = token_bound_runner_id(stripped)
    if allowed_tunnel_runner_ids is not None and bound_runner_id not in allowed_tunnel_runner_ids:
        raise ValueError(TOKEN_NOT_AUTHORIZED_REASON)
    return bound_runner_id


def create_runner_tunnel_router(
    registry: TunnelRegistry,
    *,
    allowed_tunnel_runner_ids: frozenset[str] | None = None,
    on_runner_disconnect: Callable[[str, RunnerSession], Awaitable[None]] | None = None,
    on_runner_connect: Callable[[str, RunnerSession], Awaitable[None]] | None = None,
    auth_provider: AuthProvider | None = None,
    runner_exit_reports: RunnerExitReports | None = None,
    resolve_managed_runner_owner: Callable[[str], str | None] | None = None,
    admit_managed_runner: Callable[[str], bool] | None = None,
    mint_managed_runner_token: Callable[[str, int], str | None] | None = None,
    allow_tokenless_runner_tunnel: bool = False,
) -> APIRouter:
    """Build the router hosting the ``/runners/{id}/tunnel`` WS endpoint.

    The router is intended to be mounted with ``prefix="/v1"`` (see
    ``server/app.py``) so the final path is ``/v1/runners/{id}/tunnel``.

    :param registry: The server's :class:`TunnelRegistry` instance.
        Shared with the :class:`WSTunnelTransport` that routes
        requests through registered runners.
    :param allowed_tunnel_runner_ids: Optional set of token-derived runner
        ids the server accepts, e.g. ``frozenset({"runner_token_..."})``. ``None``
        keeps shared remote-server behavior by accepting any token-bound runner id.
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
    :param allow_tokenless_runner_tunnel: Opt-in for single-user loopback servers.
        When ``False`` (the default) every tunnel must present its binding token.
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
            # Scope listing to the caller's own runners.
            if user_id is not None and session.owner is not None and session.owner != user_id:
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
        # Hide runners owned by other users.
        if (
            session is not None
            and user_id is not None
            and session.owner is not None
            and session.owner != user_id
        ):
            online = False
        add_audit_attrs(runner_id=runner_id, runner_online=online)
        result: dict[str, str | bool] = {"runner_id": runner_id, "online": online}
        if not online and runner_exit_reports is not None:
            # Host-daemon report that the runner process died (exit code
            # + log tail). Owner-scoped inside get_visible, so other
            # users' runners reveal nothing (same W6-2 posture as above).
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
        if not await _mint_allowed_beside_live_tunnel(
            registry, runner_id, request.headers.get(RUNNER_NONCE_HEADER)
        ):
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
        token_presented = RUNNER_TUNNEL_TOKEN_HEADER in ws.headers
        if not token_presented:
            refusal = _tokenless_tunnel_refusal(
                ws,
                runner_id,
                is_loopback=is_loopback,
                allow_tokenless=allow_tokenless_runner_tunnel,
                live_session=registry.get(runner_id),
            )
            if refusal is not None:
                await ws.accept()
                await ws.close(code=RUNNER_ID_MISMATCH_CLOSE_CODE, reason=refusal)
                return
            expected_runner_id = None
        else:
            try:
                expected_runner_id = _expected_runner_id_from_headers(
                    ws.headers,
                    allowed_tunnel_runner_ids=allowed_tunnel_runner_ids,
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
                    allowed_tunnel_runner_ids=None,
                )
        if expected_runner_id is not None and runner_id != expected_runner_id:
            await ws.accept()
            await ws.close(
                code=RUNNER_ID_MISMATCH_CLOSE_CODE,
                reason=RUNNER_ID_MISMATCH_REASON,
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
        # token; in no-allowlist mode (``allowed_tunnel_runner_ids is None``,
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
            if not await _admit_takeover(registry, runner_id, frame):
                await ws.close(code=RUNNER_SLOT_BUSY_CLOSE_CODE, reason=RUNNER_SLOT_BUSY_REASON)
                return
            # Durable before the tunnel takes work, so another replica cannot settle
            # this runner's running sessions as orphaned once it is accepted here.
            await session_live_state.stamp_runner_liveness(runner_id)
            session = registry.register(
                runner_id,
                ws,
                frame,
                owner=tunnel_owner,
                token_authenticated=token_presented,
            )
            session.diagnostics.settings.update(
                tunnel_side="server",
                app_ping_interval_s=PING_INTERVAL_S,
                app_silence_timeout_s=PING_INTERVAL_S * PING_MISS_THRESHOLD,
                protocol_keepalive_source="unavailable_from_asgi",
            )
            session.diagnostics.frame_received()
            _logger.info(
                "Runner %s connected (version=%s, harnesses=%s)",
                runner_id,
                frame.runner_version,
                frame.harnesses,
                extra=debug_event(
                    "runner_tunnel",
                    phase="connected",
                    runner_id=runner_id,
                    version=frame.runner_version,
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
        try:
            await session.diagnostics.send(ws.send_text, frame.data, app_ping_ts=frame.app_ping_ts)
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
                session.last_pong_ts = resp_frame.ts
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
    if not managed_host_keepalive.is_enabled():
        await asyncio.sleep(PING_INTERVAL_S)
    while True:
        # Check if any frame arrived recently (not just pongs).
        elapsed = registry.seconds_since_last_frame(session)
        if elapsed is None:
            return
        if elapsed > PING_INTERVAL_S * PING_MISS_THRESHOLD:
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
                PING_MISS_THRESHOLD,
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
            try:
                await ws.close(code=4003, reason="ping timeout")
            except RuntimeError:
                _logger.debug("Runner %s websocket already closed during ping timeout", runner_id)
            return
        # Still within the liveness window — refresh the row so the
        # freshness gate keeps the runner in the online set cross-replica.
        # Best-effort and deduplicated inside the chokepoint; the enqueue
        # inherits this handler's workspace scope via copy_context.
        session_live_state.touch_runner_liveness([runner_id])
        try:
            ping_ts = int(time.time() * 1000)
            await registry.send_text(
                session,
                encode_frame(PingFrame(ts=ping_ts)),
                app_ping_ts=ping_ts,
            )
        except Exception:  # noqa: BLE001 -- any send failure ends the ping loop cleanly.
            return
        await asyncio.sleep(PING_INTERVAL_S)
