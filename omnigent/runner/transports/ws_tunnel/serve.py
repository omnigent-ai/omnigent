"""Runner-side adapter: receive ``request`` frames, dispatch via ASGI,
frame responses back (Phase 4).

Per ``designs/RUNNER.md`` §3 "Sketch of the adapters", the runner
accepts incoming ``request`` frames and calls the runner's FastAPI
app via ASGI directly — no TCP listener needed. Responses are framed
back as ``response.head`` + N × ``response.body`` + ``response.end``.

This module ships the runner-side WebSocket client loop and the ASGI
dispatcher it invokes for each incoming ``request`` frame.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import errno
import ipaddress
import json
import logging
import math
import os
import random
import socket
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TypeAlias, TypedDict, cast
from urllib.parse import quote, urlsplit, urlunsplit

from starlette.types import ASGIApp, Message, Scope
from websockets.exceptions import (
    ConnectionClosed,
    ConnectionClosedOK,
    InvalidURI,
    WebSocketException,
)
from websockets.protocol import State

from omnigent.cli_invocation import cli_invocation
from omnigent.debug_logging import debug_event, runner_primary_session_id
from omnigent.runner.identity import (
    OMNIGENT_INTERNAL_WS_ORIGIN,
    RUNNER_SIGN_IN_PENDING_WAIT_S,
    RUNNER_SLICE_KEY_ENV_VAR,
    RUNNER_TUNNEL_TOKEN_HEADER,
    mark_sign_in_pending,
    touch_connect_marker,
)
from omnigent.runner.transports.ws_tunnel.binary_requests import (
    BINARY_REQUEST_BODY_CAPABILITY,
    BINARY_REQUEST_DISPATCH_TIMEOUT_S,
    BinaryRequestError,
    decode_binary_request,
)
from omnigent.runner.transports.ws_tunnel.diagnostics import TunnelDiagnostics
from omnigent.runner.transports.ws_tunnel.event_delivery import RunnerEventDispatcher
from omnigent.runner.transports.ws_tunnel.frames import (
    CAP_NATIVE_STREAM_RECOVERY,
    CAP_REQUEST_BODY_CHUNKS,
    CHUNKED_BODY_ENCODING,
    EVENT_INGEST_CAPABILITY,
    RUNNER_IDLE_SHUTDOWN_CLOSE_REASON,
    BodyChunk,
    EventAckFrame,
    EventReadyFrame,
    HelloFrame,
    PingFrame,
    PongFrame,
    RequestCancelFrame,
    RequestFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    WSCloseFrame,
    WSFrame,
    WSOpenFrame,
    decode_body,
    decode_body_chunk,
    decode_frame,
    encode_body,
    encode_frame,
)
from omnigent.runtime.websocket_metrics import (
    classify_disconnect_reason,
    record_websocket_connected,
    record_websocket_disconnected,
    websocket_close_code,
    websocket_close_reason,
    websocket_rate_limit_hint,
)
from omnigent.util.suspend_watch import watch_for_resume
from omnigent.util.tls import client_ssl_context
from omnigent.util.tunnel_limits import (
    RUNNER_TUNNEL_MAX_MESSAGE_BYTES,
    RUNNER_TUNNEL_SILENCE_TIMEOUT_S,
    TUNNEL_KEEPALIVE_PING_INTERVAL_S,
    TUNNEL_KEEPALIVE_PING_TIMEOUT_S,
    tunnel_auth_retry_delay_s,
)
from omnigent.util.ws_proxy import (
    open_proxy_connect_socket,
    redact_proxy_url,
    ws_env_proxy_url,
)

_logger = logging.getLogger(__name__)

_ASGIApp: TypeAlias = ASGIApp

# Reconnect backoff: 0.5 s initial, 10 s cap, ±50% jitter. The
# jitter spreads simultaneous reconnects from many runners across
# each backoff window so a server restart doesn't see a synchronised
# WS-accept spike.
#
# The cap is tuned against the parent CLI's runner-startup budget
# (``omnigent.chat._wait_for_remote_runner``, currently 60 s).
# An older 30 s cap meant a single bad attempt could eat half the
# budget before the next reconnect even tried, so transient
# disconnects during startup looked like total failure to the
# polling parent. 10 s keeps each retry visible inside the budget
# while still backing off enough not to hammer a slow server.
_INITIAL_RECONNECT_DELAY_S = 0.5
_MAX_RECONNECT_DELAY_S = 10.0
_RECONNECT_JITTER_FRACTION = 0.5
# Minimum live duration before a dropped connection resets the backoff counter.
# Connections that die within 1-2 s are flaps; 5 s is comfortably above that.
_STABLE_CONNECTION_DURATION_S = 5.0
_FATAL_SERVER_CLOSE_CODES = {4001, 4002, 4004, 4500}
# Both 401 and 403 are treated as refreshable: the server may return 403
# (not 401) when a previously-valid token expires while the machine is
# offline or sleeping. A fresh token from the factory is obtained and the
# connection is retried with normal backoff (a connected runner's later retries
# wait the slower auth backoff, tunnel_auth_retry_delay_s). After
# _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS consecutive rejections a runner that
# never upgraded gives up — a genuinely-forbidden runner must not
# busy-reconnect forever.
_REFRESHABLE_HTTP_STATUSES = {401, 403}
# Maximum consecutive HTTP 401/403 rejections before a runner that has NEVER
# completed an upgrade exits. A runner that HAS served this tunnel is exempt:
# it already proved its credentials, so a later 401/403 is almost always a
# network-path artifact (a dropped VPN whose proxy answers the upgrade before
# it reaches the server) and exiting would kill every conversation on the
# runner. Mirrors the host tunnel's status classification.
_HTTP_AUTH_REJECTION_FATAL_ATTEMPTS = 3
# Routine server-initiated recycles, NOT errors: 1012 "service restart" and
# 1001 "going away" (and a 502 upgrade rejection) are how the Databricks Apps
# ingress cycles long-lived WebSockets out from under a healthy app. The
# server *wants* a prompt reconnect, so we reset the backoff to its minimum
# instead of escalating toward the cap — escalating would leave the runner
# unregistered (and messages undeliverable) for seconds on every recycle,
# which is the dominant on-app reliability failure.
_TUNNEL_RECYCLE_CLOSE_CODES = {1001, 1012}
_TUNNEL_RECYCLE_HTTP_STATUSES = {502}
# Uniform spread (not the ±50% jitter above) for a server-initiated recycle
# reconnect: decorrelates a rollout's simultaneous recycles across replicas,
# while staying far inside the server's 10-20s disconnect grace window.
_RECYCLE_RECONNECT_MIN_S = 0.5
_RECYCLE_RECONNECT_MAX_S = 3.0
# A rate-limited upgrade (HTTP 429) or close (1013) backs off from 1 s to a minute with
# jitter, waiting at least the server's hint plus up to 20%.
_RATE_LIMIT_BACKOFF_BASE_S = 1.0
_RATE_LIMIT_BACKOFF_CAP_S = 60.0
_RATE_LIMIT_HINT_JITTER = 0.2
# Longest server hint honored, so a bad header can't park a runner for hours.
_RATE_LIMIT_MAX_HINT_S = 120.0
# While a turn is in flight and the server gives a hint, the backoff stops doubling here:
# the server holds a turn for its lost runner only through a 90 s grace.
_IN_TURN_RATE_LIMIT_CAP_S = 10.0
_RUNNER_TUNNEL_CLOSE_TIMEOUT_S = 0.25
_RUNNER_TUNNEL_OPEN_TIMEOUT_S = 10.0
# In-flight requests can own inference; preserve their existing keepalive tolerance.
_RUNNER_TUNNEL_REQUEST_SILENCE_TIMEOUT_S = (
    TUNNEL_KEEPALIVE_PING_INTERVAL_S + TUNNEL_KEEPALIVE_PING_TIMEOUT_S
)
# Close timeout for a *graceful* (idle-reaper) shutdown. Larger than the
# snappy reconnect close above because completing the WebSocket close
# handshake is what confirms the server read our end-of-stream ([DONE])
# frames: the peer cannot send its Close reply until it has read every
# frame we sent before our Close (WebSocket/TCP ordering), so a completed
# handshake proves delivery. Sized for a real remote-server round-trip, not
# loopback. Only paid on graceful shutdown; server-initiated recycles close
# via the exception path where our close() is already a no-op.
_GRACEFUL_SHUTDOWN_CLOSE_TIMEOUT_S = 5.0

# Dial + CONNECT-handshake budget for a mandatory egress proxy.
_PROXY_CONNECT_TIMEOUT_S = _RUNNER_TUNNEL_OPEN_TIMEOUT_S
# Bound on how long the graceful drain waits for in-flight dispatch tasks
# (the ``GET /stream`` relays, plus any live request) to finish after the
# end-of-stream sentinel is enqueued. A task still running past this is
# cancelled — a stuck stream must not wedge shutdown forever.
_GRACEFUL_SHUTDOWN_DRAIN_TIMEOUT_S = 5.0
# Leave time for credential retries before a proxy's 24-hour hard close.
_DEFAULT_TUNNEL_RENEWAL_S = 23 * 3600.0 + 50 * 60.0
_TUNNEL_RENEWAL_RETRY_S = 60.0
_TUNNEL_RENEWAL_REASON = "scheduled tunnel renewal"
# A cancellation acknowledgement must not delay cancellation on a stalled socket.
_CANCELLED_RESPONSE_END_TIMEOUT_S = 1.0
RUNNER_TUNNEL_REJECTION_PREFIX = "runner tunnel rejected by server "
# Cap on the rejected-upgrade body quoted in logs: an edge or proxy
# can answer with a multi-KB HTML page. Matches the host tunnel's cap.
_REJECTION_BODY_MAX_CHARS = 300
# Raised instead of the rejection above when the runner had no credential
# to send, so the message names the local cause rather than the server.
RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX = "runner tunnel has no credential available "


def _reauth_hint(server_url: str | None) -> str:
    """Build the re-authentication hint for a fatal tunnel auth failure.

    :param server_url: The runner's server URL, e.g.
        ``"https://ws.databricks.com/api/2.0/omnigent"``, or ``None``.
    :returns: e.g. ``"run `omnigent login https://ws.databricks.com/omnigent`
        to re-authenticate"``.
    """
    if not server_url:
        return "check remote server authentication"
    # `omnigent login` detects the fronting workspace itself; the display
    # form keeps ``?o=``, which selects the workspace on multi-workspace hosts.
    from omnigent.util.server_url import display_server_url

    return f"run `{cli_invocation()} login {display_server_url(server_url)}` to re-authenticate"


class RunnerTunnelAuthRejectedError(RuntimeError):
    """The tunnel's credential was refused or is unavailable."""


# Schemes that, when surfaced through ``InvalidURI.uri``, indicate
# the WebSocket upgrade request was redirected somewhere the
# websockets library cannot follow. The common case on Databricks
# Apps is an unauthenticated request being redirected to the OAuth
# login page (``https://<workspace>/oidc/oauth2/v2.0/authorize?…``).
# A runner that has already served this tunnel retries these with
# refreshed credentials (an expired bearer surfaces as this redirect,
# not a 401); a runner that never connected exits fatally after
# ``_LOGIN_REDIRECT_FATAL_ATTEMPTS`` instead of looping forever
# against an endpoint it can never upgrade.
_AUTH_REDIRECT_SCHEMES = {"http", "https"}

# Consecutive login-page redirects tolerated on a runner that has NEVER
# completed a WS upgrade in this process. A single redirect can be a
# server mid-restart (the Apps OAuth proxy answers before the app is
# ready), so a couple of retries rule out a blip; past that, a runner
# with no prior successful upgrade is almost certainly unauthenticated
# and must fail loud. A runner that HAS connected keeps retrying with
# refreshed credentials, so an expired bearer (e.g. after the machine
# slept through a token's lifetime) never kills a live session — this
# mirrors the host tunnel's ``_LOGIN_REDIRECT_FATAL_ATTEMPTS`` posture.
_LOGIN_REDIRECT_FATAL_ATTEMPTS = 3

# A never-connected runner with a pending host sign-in polls before upgrading.
# Keep this wait below the host connect watchdog's deadline so a runner waiting
# for credentials is not reported as hung.
_SIGN_IN_PENDING_WAIT_S = RUNNER_SIGN_IN_PENDING_WAIT_S
_SIGN_IN_PENDING_POLL_INTERVAL_S = 2.0


def _tunnel_renewal_interval_s() -> float | None:
    """Read the connection age limit; zero disables proactive renewal."""
    raw = os.environ.get("OMNIGENT_RUNNER_TUNNEL_RENEWAL_S")
    if raw is None:
        return _DEFAULT_TUNNEL_RENEWAL_S
    try:
        value = float(raw)
        if math.isfinite(value) and value >= 0:
            return value or None
    except ValueError:
        pass
    _logger.warning(
        "Invalid OMNIGENT_RUNNER_TUNNEL_RENEWAL_S; using the default connection age",
        extra={"session_id": runner_primary_session_id()},
    )
    return _DEFAULT_TUNNEL_RENEWAL_S


def _tunnel_renewal_delay_s(interval_s: float) -> float:
    """Pick this connection's renewal age; jitter only shortens the interval.

    Subtracts up to the smaller of five minutes or 1% so a fleet started
    together does not renew in lockstep.
    """
    jitter_s = min(300.0, interval_s * 0.01)
    return random.uniform(interval_s - jitter_s, interval_s)


def _targets_recorded_local_server(server_url: str) -> bool:
    """Whether the runner's tunnel goes to this user's pidfile-recorded local server.

    The upgrade carries the runner's bearer and binding token. If that server exited and another
    user took its port, connecting would hand both to them, so connects to it check the listener's
    owner. Other loopback servers (a Docker-published port, a shared server under a service
    account) and remote servers connect as before, as do Windows runners, which have no listener
    owner to read.

    :param server_url: The runner's server URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``True`` when connects must check the listener's owner.
    """
    if sys.platform == "win32" or not _is_loopback_url(server_url):
        return False
    from omnigent.host.local_server import local_url_is_recorded_server

    return local_url_is_recorded_server(server_url)


def _is_loopback_url(server_url: str) -> bool:
    """Whether *server_url* names a loopback host, so a remote runner skips importing the check.

    :param server_url: The runner's server URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``True`` for ``localhost``, ``*.localhost`` and loopback IP literals.
    """
    try:
        host = urlsplit(server_url).hostname
    except ValueError:
        return False
    if host is None:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_listener_is_foreign(server_url: str) -> bool:
    """Whether *server_url*'s loopback listener is another uid's or unidentified.

    ``OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK=0`` turns the check off.

    :param server_url: The runner's server URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``True`` when connecting could hand the tokens to another user.
    """
    from omnigent.host.local_server import local_url_has_foreign_listener

    return local_url_has_foreign_listener(server_url)


async def dispatch_via_asgi(
    app: _ASGIApp,
    frame: RequestFrame,
    send_text: Callable[[str], Awaitable[None]],
    body: bytes | None = None,
    *,
    raw_body: bytes | None = None,
    is_tunnel_open: Callable[[], bool] | None = None,
) -> None:
    """Run a tunneled ``request`` frame through the runner's ASGI app
    and stream the response back as frames via ``send_text``.

    :param app: The runner's FastAPI app (which is an ASGI callable).
    :param frame: The incoming ``request`` frame the server sent.
    :param send_text: Async callback that writes a frame onto the
        WebSocket back to the server (typically ``ws.send_text``).
    :param body: The request body reassembled from its chunks, for a frame
        whose body didn't ride inside it.
    :param raw_body: Raw envelope bytes, bypassing JSON body decoding when present.
    :param is_tunnel_open: Optional socket-state check to skip cancellation ends after close.
    """
    if body is not None:
        body_bytes = body
    else:
        body_bytes = raw_body
        if body_bytes is None:
            body_bytes = decode_body(frame.body, frame.encoding) if frame.body is not None else b""
    from omnigent.runner.session_instructions_refresh import refresh_only

    app = refresh_only(app)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": frame.method,
        "scheme": "http",
        "path": frame.path,
        "raw_path": frame.path.encode("utf-8"),
        "query_string": frame.query_string.encode("utf-8"),
        "headers": [(k.lower().encode("utf-8"), v.encode("utf-8")) for k, v in frame.headers],
        "server": ("runner", 0),
        "client": ("tunnel", 0),
        "root_path": "",
    }

    body_sent = False
    response_status: list[int] = []
    response_headers_raw: list[tuple[bytes, bytes]] = []
    head_sent_to_ws: bool = False
    terminal_send_task: asyncio.Future[None] | None = None

    def consume_terminal_send_exception(task: asyncio.Future[None]) -> None:
        if not task.cancelled():
            task.exception()

    async def send_end(error: str | None = None) -> None:
        nonlocal terminal_send_task
        if terminal_send_task is None:
            terminal_send_task = asyncio.ensure_future(
                send_text(encode_frame(ResponseEndFrame(id=frame.id, error=error)))
            )
            terminal_send_task.add_done_callback(consume_terminal_send_exception)
        await asyncio.shield(terminal_send_task)

    async def receive() -> Message:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {
                "type": "http.request",
                "body": body_bytes,
                "more_body": False,
            }
        # After the full request body is delivered, do not synthesize
        # ``http.disconnect``. Starlette's StreamingResponse listens
        # for disconnects concurrently with body iteration; returning
        # disconnect here makes it cancel the stream before the runner
        # can proxy harness SSE chunks. A real tunnel disconnect or
        # request.cancel frame cancels the dispatch task, which also
        # cancels this receive wait.
        disconnect: asyncio.Future[Message] = asyncio.get_running_loop().create_future()
        return await disconnect

    async def send(event: Message) -> None:
        nonlocal head_sent_to_ws
        ev_type = event.get("type")
        if ev_type == "http.response.start":
            response_status.append(event["status"])
            response_headers_raw[:] = list(event.get("headers", []))
            await send_text(
                encode_frame(
                    ResponseHeadFrame(
                        id=frame.id,
                        status=event["status"],
                        headers=[
                            [k.decode("latin-1"), v.decode("latin-1")]
                            for k, v in event.get("headers", [])
                        ],
                    )
                )
            )
            head_sent_to_ws = True
        elif ev_type == "http.response.body":
            chunk = event.get("body", b"")
            if chunk:
                # Pick body encoding based on the response's
                # content-type header — utf-8 for text-shaped, base64
                # otherwise (binary file downloads).
                content_type = "application/octet-stream"
                for k, v in response_headers_raw:
                    if k.lower() == b"content-type":
                        content_type = v.decode("latin-1", errors="replace")
                        break
                body_str, encoding = encode_body(chunk, content_type)
                await send_text(
                    encode_frame(
                        ResponseBodyFrame(
                            id=frame.id,
                            body=body_str,
                            encoding=encoding,
                        )
                    )
                )
            if not event.get("more_body", False):
                await send_end()

    deadline = asyncio.timeout(BINARY_REQUEST_DISPATCH_TIMEOUT_S if raw_body is not None else None)
    try:
        async with deadline:
            await app(scope, receive, send)
    except asyncio.CancelledError as cancellation:
        try:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_CANCELLED_RESPONSE_END_TIMEOUT_S):
                    if is_tunnel_open is None or is_tunnel_open():
                        await send_end("runner_request_cancelled")
        finally:
            if terminal_send_task is not None and not terminal_send_task.done():
                terminal_send_task.cancel()
            raise cancellation
    except Exception:
        # If the app crashed BEFORE sending head, surface a 500 so
        # the server's request-side awaiter doesn't hang. If it
        # crashed AFTER head, it's already streaming — send an
        # error-flagged ResponseEndFrame so the server-side consumer
        # sees an exception rather than a clean EOF after partial body.
        if not head_sent_to_ws:
            await send_text(
                encode_frame(
                    ResponseHeadFrame(
                        id=frame.id,
                        status=504 if deadline.expired() else 500,
                        headers=[["content-type", "application/json"]],
                    )
                )
            )
            await send_text(
                encode_frame(
                    ResponseBodyFrame(
                        id=frame.id,
                        body=(
                            '{"error": "runner_dispatch_timeout"}'
                            if deadline.expired()
                            else '{"error": "runner_dispatch_failed"}'
                        ),
                        encoding="utf-8",
                    )
                )
            )
        # Reuse an in-flight terminal send instead of racing a second end frame.
        if terminal_send_task is None:
            # Only flag the end frame as an error when head was already sent;
            # the pre-head error response closes cleanly.
            end_error = (
                ("runner_request_timeout" if deadline.expired() else "runner_stream_error")
                if head_sent_to_ws
                else None
            )
            await send_end(end_error)
        raise


class _TunnelActivityKwargs(TypedDict, total=False):
    """Optional activity callbacks forwarded to each tunnel connection."""

    on_activity: Callable[[], None]
    report_keep_warm: Callable[[], bool]


async def serve_tunnel(
    app: _ASGIApp,
    *,
    server_url: str,
    runner_id: str,
    runner_version: str,
    auth_token: str | None = None,
    tunnel_token: str | None = None,
    auth_token_factory: Callable[[], str | None] | None = None,
    on_reconnect: Callable[[], Awaitable[None]] | None = None,
    on_activity: Callable[[], None] | None = None,
    report_keep_warm: Callable[[], bool] | None = None,
    shutdown_event: asyncio.Event | None = None,
    on_graceful_shutdown: Callable[[], None] | None = None,
    direct_attach_port: int | None = None,
    direct_attach_token: str | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
    turn_in_flight: Callable[[], bool] | None = None,
) -> None:
    """Keep a runner WebSocket tunnel connected to a server.

    The runner is the WebSocket client: it connects to the server's
    ``/v1/runners/{runner_id}/tunnel`` endpoint, sends a hello frame,
    then dispatches incoming request frames through the runner ASGI
    app. Disconnects retry forever with capped backoff so starting
    the runner before the local server is available is valid.

    When *auth_token_factory* is provided, a fresh bearer token is
    obtained before each reconnect attempt so that expired OAuth
    tokens are transparently refreshed. On HTTP 401, the factory is
    called once more before giving up — this handles the edge case
    where the proactively refreshed token was already near expiry.

    :param app: Runner ASGI application.
    :param server_url: HTTP(S) server base URL, e.g.
        ``"http://127.0.0.1:6767"``.
    :param runner_id: Stable runner id, e.g.
        ``"runner_0123456789abcdef"``.
    :param runner_version: Runner version string, e.g. ``"0.1.0"``.
    :param auth_token: Optional bearer token for authenticated
        remote tunnel endpoints. Used as the initial token and as
        a fallback when *auth_token_factory* fails.
    :param tunnel_token: Optional secret token that binds this
        WebSocket tunnel to *runner_id*.
    :param auth_token_factory: Optional sync callable that returns
        a fresh bearer token string (or ``None``). Called via
        ``asyncio.to_thread`` before each reconnect. Typical
        implementation: ``lambda: _read_databrickscfg(profile).token``.
    :param on_reconnect: Optional async callback fired after a
        successful reconnect (not on the initial connect). Used
        by the runner to do a catch-up scan for missed messages
        (Step 8.5 Scenario B).
    :param on_activity: Optional sync callback fired for real
        server-to-runner work frames. Tunnel pings are excluded so
        keepalives do not keep an otherwise idle runner alive.
    :param report_keep_warm: Optional sync callback whose result rides on each
        pong as ``keep_warm``, so the server extends a managed sandbox only while
        the runner wants it kept warm.
    :param shutdown_event: Optional event that, when set, requests a
        *graceful* tunnel shutdown: the current connection stops reading new
        frames, waits for in-flight ``GET /stream`` dispatch tasks to finish
        (so their ``[DONE]`` end-of-stream frames are emitted), closes the
        WebSocket with a normal close handshake (which confirms the peer
        received those frames), and then ``serve_tunnel`` returns instead of
        reconnecting. This is how the idle reaper tears the tunnel down without
        the server seeing an abrupt drop (``runner_disconnected``).
    :param on_graceful_shutdown: Optional sync callback fired once, on the
        active connection, just before the graceful drain begins. Used to
        enqueue the ``[DONE]`` sentinel onto every session stream so the
        awaited dispatch tasks actually complete.
    :param turn_in_flight: Optional sync callback that reports whether a turn
        is running on this runner. While one is, or *event_dispatcher* still
        holds events for the server, a rate-limited redial that carries a
        server hint backs off to at most ``_IN_TURN_RATE_LIMIT_CAP_S`` so the
        runner is back before the server gives up on the turn.
    :returns: Returns when *shutdown_event* triggers a graceful shutdown;
        otherwise never returns during normal operation.
    """
    _start_workspace_upload_hello_probe(app)
    delay_s = _INITIAL_RECONNECT_DELAY_S
    # Separate from delay_s: only a healthy connection resets it, not an unrelated failure.
    rate_limit_delay_s = 0.0
    renewal_interval_s = _tunnel_renewal_interval_s()
    auth_prepared = False
    tunnel_url = _tunnel_url(server_url, runner_id)
    # Decided once, at start, when the host that spawned this runner has just reached the
    # recorded server. A stopped server's pidfile is removed or rewritten for a new port, which
    # is exactly when another user can take this one.
    check_listener_owner = _targets_recorded_local_server(server_url)
    foreign_listener_logged = False
    # Set on the first accepted WS upgrade. Distinguishes a runner that
    # never authenticated (login redirects turn fatal after a short
    # streak; no catch-up scan) from a live runner whose bearer expired
    # mid-session (login redirects retry with refreshed credentials
    # forever).
    ever_connected = False
    # Consecutive login-page redirects; reset by a successful upgrade.
    login_redirect_streak = 0
    # HTTP 401/403 rejections; only a successful upgrade resets it. Paces the auth backoff.
    http_auth_rejection_streak = 0
    connected_this_attempt = False
    connect_monotonic: float | None = None
    # Debug-log correlation: the attempt ordinal within the current reconnect
    # streak (reset once a connected attempt ends), and when the last accepted
    # connection ended, so the next ``runner_connected`` row carries the outage
    # the server actually saw.
    attempt = 0
    disconnected_monotonic: float | None = None
    # When this never-connected runner started waiting for a pending sign-in.
    sign_in_wait_started: float | None = None
    # A repeated sign-in cannot extend this launch's bounded wait.
    sign_in_wait_ended = False

    def _mark_connected() -> None:
        nonlocal connected_this_attempt
        nonlocal ever_connected
        nonlocal login_redirect_streak
        nonlocal http_auth_rejection_streak
        nonlocal connect_monotonic
        record_websocket_connected("runner", reconnect=ever_connected)
        # Tell the launching host's connect watchdog this runner made it.
        touch_connect_marker()
        connected_this_attempt = True
        ever_connected = True
        login_redirect_streak = 0
        http_auth_rejection_streak = 0
        connect_monotonic = time.monotonic()

    # Set by the per-connection suspend watcher (in _serve_tunnel_once) when it
    # aborts the live tunnel after a wake from system suspend. Read at the
    # bottom of the loop to force a prompt reconnect (skip the backoff).
    woke_from_suspend = False

    def _note_resume_from_suspend() -> None:
        nonlocal woke_from_suspend
        woke_from_suspend = True

    async def _notify_reconnected() -> None:
        if on_reconnect is None:
            return
        try:
            await on_reconnect()
        except Exception:
            _logger.exception(
                "on_reconnect callback failed",
                extra=debug_event(
                    "runner_reconnect_callback_failed",
                    session_id=runner_primary_session_id(),
                    runner_id=runner_id,
                    stage="runner_connect",
                ),
            )

    while True:
        if shutdown_event is not None and shutdown_event.is_set():
            # A shutdown requested between reconnect attempts (no live
            # connection to drain): nothing to flush, just stop looping.
            mark_sign_in_pending(runner_id, None)
            return
        connected_this_attempt = False
        disconnect_error: BaseException | None = None
        close_details: _CloseDetails | None = None
        try:
            if not auth_prepared:
                auth_token = await _refresh_auth_token(auth_token, auth_token_factory)
            auth_prepared = False
            pending = (
                await _sign_in_pending(auth_token_factory)
                if not ever_connected and not sign_in_wait_ended
                else False
            )
        except BaseException:
            mark_sign_in_pending(runner_id, None)
            raise
        if not ever_connected and not sign_in_wait_ended:
            if pending and sign_in_wait_started is None:
                sign_in_wait_started = time.monotonic()
                mark_sign_in_pending(runner_id, sign_in_wait_started + _SIGN_IN_PENDING_WAIT_S)
                _logger.warning(
                    "Runner tunnel is waiting up to %.0fs for the host sign-in to finish",
                    _SIGN_IN_PENDING_WAIT_S,
                    extra=debug_event(
                        "runner_tunnel_sign_in_wait_started",
                        session_id=runner_primary_session_id(),
                        runner_id=runner_id,
                    ),
                )
            if sign_in_wait_started is not None:
                waited_s = time.monotonic() - sign_in_wait_started
                if pending and waited_s < _SIGN_IN_PENDING_WAIT_S:
                    try:
                        await asyncio.sleep(_SIGN_IN_PENDING_POLL_INTERVAL_S)
                    except BaseException:
                        mark_sign_in_pending(runner_id, None)
                        raise
                    continue
                sign_in_wait_ended = True
                mark_sign_in_pending(runner_id, None)
                if not pending:
                    # Sign-in can finish between the token call and the flag read.
                    auth_token = await _refresh_auth_token(auth_token, auth_token_factory)
                _logger.info(
                    "Runner tunnel stopped waiting for the host sign-in after %.0fs: %s",
                    waited_s,
                    "still pending" if pending else "no longer pending",
                    extra=debug_event(
                        "runner_tunnel_sign_in_wait_finished",
                        session_id=runner_primary_session_id(),
                        runner_id=runner_id,
                        outcome="timed_out" if pending else "resolved",
                        waited_s=round(waited_s, 1),
                    ),
                )
        reconnecting = ever_connected
        retry_reason = "connection closed cleanly"
        recycle = False
        # Set when this attempt's upgrade was refused with 401/403 after the runner had
        # connected; a runner that never connected keeps its quick fatal exit.
        auth_refused = False
        # True only for a server-initiated recycle (close code or 502 status);
        # unlike ``recycle``, the suspend-resume case never sets this, so it
        # keeps the tight ±50% jitter instead of the wide recycle spread.
        server_recycle = False
        attempt += 1
        connection_id = uuid.uuid4().hex

        async def _prepare_renewal(connection_id: str = connection_id) -> bool:
            nonlocal auth_token, auth_prepared
            fresh = auth_token
            failure: str | None = None
            error_type: str | None = None
            if auth_token_factory is not None:
                try:
                    # Bootstrap factories must resolve a replacement instead of
                    # returning the initial bearer they retain until rejection.
                    refresh = getattr(auth_token_factory, "refresh", None)
                    provider = (
                        cast("Callable[[], str | None]", refresh)
                        if callable(refresh)
                        else auth_token_factory
                    )
                    fresh = await asyncio.to_thread(provider)
                    if not fresh and auth_token is not None:
                        failure = "credential_unavailable"
                except Exception as exc:  # noqa: BLE001 — keep a working socket open
                    failure = "credential_refresh_failed"
                    error_type = type(exc).__name__
            if failure is not None:
                _logger.warning(
                    "runner tunnel renewal deferred: %s",
                    failure,
                    extra=debug_event(
                        "runner_tunnel_renewal_deferred",
                        session_id=runner_primary_session_id(),
                        runner_id=runner_id,
                        connection_id=connection_id,
                        reason=failure,
                        error_type=error_type,
                    ),
                )
                return False
            auth_token = fresh
            auth_prepared = True
            return True

        diagnostics = TunnelDiagnostics()
        try:
            # Linux reads /proc; macOS runs netstat and lsof, so it checks off the event loop.
            foreign = check_listener_owner and (
                _local_listener_is_foreign(server_url)
                if sys.platform.startswith("linux")
                else await asyncio.to_thread(_local_listener_is_foreign, server_url)
            )
            if foreign:
                if not foreign_listener_logged:
                    foreign_listener_logged = True
                    _logger.warning(
                        "Not connecting the runner tunnel: the listener at %s is not verifiably "
                        "this user's local Omnigent server; retrying. If that server was stopped "
                        "and its pidfile is stale, run `omnigent server stop`, or set "
                        "OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK=0.",
                        server_url,
                    )
                raise ConnectionRefusedError(
                    errno.ECONNREFUSED,
                    f"the listener at {server_url} is not verifiably this user's local server",
                )
            activity_kwargs: _TunnelActivityKwargs = {}
            if on_activity is not None:
                activity_kwargs["on_activity"] = on_activity
            if report_keep_warm is not None:
                activity_kwargs["report_keep_warm"] = report_keep_warm
            close_details = await _serve_tunnel_once(
                app,
                tunnel_url=tunnel_url,
                server_url=server_url,
                runner_id=runner_id,
                runner_version=runner_version,
                auth_token=auth_token,
                tunnel_token=tunnel_token,
                shutdown_event=shutdown_event,
                on_graceful_shutdown=on_graceful_shutdown,
                on_connected=_mark_connected,
                on_ready=_notify_reconnected if reconnecting else None,
                on_resume_note=_note_resume_from_suspend,
                direct_attach_port=direct_attach_port,
                direct_attach_token=direct_attach_token,
                connection_id=connection_id,
                reconnect=reconnecting,
                attempt=attempt,
                disconnected_monotonic=disconnected_monotonic,
                event_dispatcher=event_dispatcher,
                diagnostics=diagnostics,
                renewal_interval_s=renewal_interval_s,
                on_prepare_renewal=_prepare_renewal,
                **activity_kwargs,
            )
            # A graceful shutdown drains and closes the connection cleanly,
            # then returns here; stop looping instead of reconnecting.
            if shutdown_event is not None and shutdown_event.is_set():
                return
            # Any other clean close keeps the ladder; a healthy connection resets it below.
            if close_details is not None and close_details.scheduled_renewal:
                delay_s = _INITIAL_RECONNECT_DELAY_S
                recycle = True
                retry_reason = f"{_TUNNEL_RENEWAL_REASON}; reconnecting promptly"
            elif close_details is not None and close_details.code in _TUNNEL_RECYCLE_CLOSE_CODES:
                delay_s = _INITIAL_RECONNECT_DELAY_S
                recycle = True
                server_recycle = True
                retry_reason = (
                    f"server recycled the tunnel (close {close_details.code}); "
                    "reconnecting promptly"
                )
        except asyncio.CancelledError as exc:
            disconnect_error = exc
            raise
        except WebSocketException as exc:
            disconnect_error = exc
            redirect_url = _websocket_auth_redirect_url(exc)
            if redirect_url is not None:
                login_redirect_streak += 1
                await asyncio.to_thread(_prepare_auth_retry, auth_token_factory)
                # The websockets library auto-followed a redirect away
                # from our ws:// endpoint to an http(s):// URL —
                # typically the Databricks App login page. On a runner
                # that never authenticated this is a credentials
                # problem retrying can't fix, so after a short streak
                # (allowing for a server mid-restart) fail loud with
                # the actual URL. On a runner that HAS served this
                # tunnel it usually means the bearer expired
                # mid-session (Apps signals that as this redirect, not
                # a 401) — keep retrying: the loop-top refresh mints a
                # fresh token each attempt, so the session survives
                # once credentials become valid again.
                if not ever_connected and login_redirect_streak >= _LOGIN_REDIRECT_FATAL_ATTEMPTS:
                    raise RunnerTunnelAuthRejectedError(
                        f"{RUNNER_TUNNEL_REJECTION_PREFIX}"
                        f"(redirect to non-WebSocket URL {redirect_url} "
                        f"persisted across {login_redirect_streak} attempts); "
                        "the server likely requires auth — "
                        f"{_reauth_hint(server_url)}, or "
                        f"run `{cli_invocation()} setup` to configure credentials"
                    ) from exc
                retry_reason = (
                    f"login-page redirect during upgrade ({redirect_url}); "
                    "retrying with refreshed credentials"
                )
            else:
                http_status = _websocket_http_status(exc)
                if http_status is not None and http_status in _REFRESHABLE_HTTP_STATUSES:
                    rejection_body = _websocket_rejection_body(exc)
                    http_auth_rejection_streak += 1
                    if (
                        not ever_connected
                        and auth_token is None
                        and auth_token_factory is not None
                        and (
                            not getattr(auth_token_factory, "declined", False)
                            or getattr(auth_token_factory, "declined_without_proxy_bearer", False)
                        )
                        and http_auth_rejection_streak >= _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS
                    ):
                        # Same streak as the rejection below: a transient mint
                        # failure (factory returned None) still gets the loop-top
                        # re-mint; only the message names the local cause.
                        raise RunnerTunnelAuthRejectedError(
                            f"{RUNNER_TUNNEL_NO_CREDENTIAL_PREFIX}"
                            f"(HTTP {http_status} persisted across "
                            f"{http_auth_rejection_streak} unauthenticated attempts; the "
                            "credential source returned no token, e.g. the host "
                            "credential service's grant expired or was rejected); "
                            f"{_reauth_hint(server_url)}"
                        ) from exc
                    if (
                        not ever_connected
                        and http_auth_rejection_streak >= _HTTP_AUTH_REJECTION_FATAL_ATTEMPTS
                    ):
                        raise RunnerTunnelAuthRejectedError(
                            f"{RUNNER_TUNNEL_REJECTION_PREFIX}"
                            f"(HTTP {http_status} persisted across "
                            f"{http_auth_rejection_streak} attempts); "
                            f"{_reauth_hint(server_url)}"
                        ) from exc
                    auth_refused = ever_connected
                    # The rejection proves the server requires auth: drop the cached token
                    # and any recoverable mint decline so the guarded loop-top refresh re-mints.
                    await asyncio.to_thread(_prepare_auth_retry, auth_token_factory)
                    retry_reason = f"HTTP {http_status}; retrying with refreshed token"
                    if ever_connected:
                        # Escalate the backoff rather than resetting it: a rejection
                        # that outlives the token refresh is a network path answering
                        # the upgrade, and the base delay would retry every ~0.5s for
                        # the whole outage.
                        _logger.warning(
                            "HTTP %d after a successful upgrade (%d in a row); sign-in "
                            "required if it persists: %s, or check VPN/network "
                            "connectivity. Retrying, backing off to about every 5 minutes: %s",
                            http_status,
                            http_auth_rejection_streak,
                            _reauth_hint(server_url),
                            rejection_body or "no response body",
                            extra={"session_id": runner_primary_session_id()},
                        )
                    else:
                        _logger.info(
                            "HTTP %d; invalidated auth token, retrying",
                            http_status,
                            extra={"session_id": runner_primary_session_id()},
                        )
                        delay_s = _INITIAL_RECONNECT_DELAY_S
                else:
                    close_code = _websocket_close_code(exc)
                    if close_code in _FATAL_SERVER_CLOSE_CODES:
                        raise RuntimeError(
                            f"{RUNNER_TUNNEL_REJECTION_PREFIX}"
                            f"(close code {close_code}); check frame protocol compatibility"
                        ) from exc
                    if (
                        close_code in _TUNNEL_RECYCLE_CLOSE_CODES
                        or http_status in _TUNNEL_RECYCLE_HTTP_STATUSES
                    ):
                        # Routine ingress recycle — reconnect promptly, don't
                        # escalate the backoff (which would leave the runner
                        # unregistered for seconds each recycle and drop
                        # in-flight message delivery).
                        delay_s = _INITIAL_RECONNECT_DELAY_S
                        recycle = True
                        server_recycle = True
                        detail = (
                            f"close {close_code}" if close_code else f"HTTP {http_status or 0}"
                        )
                        retry_reason = (
                            f"server recycled the tunnel ({detail}); reconnecting promptly"
                        )
                    else:
                        retry_reason = str(exc)
        except (ConnectionError, OSError, ValueError) as exc:
            disconnect_error = exc
            retry_reason = str(exc)
        except BaseException as exc:
            # Unexpected post-connect failures (e.g. a raising callback) must
            # not be recorded as clean peer closes.
            disconnect_error = exc
            raise
        finally:
            # Classified once, for the counter and the debug-log row alike.
            local_shutdown = (
                shutdown_event is not None and shutdown_event.is_set()
            ) or isinstance(disconnect_error, asyncio.CancelledError)
            scheduled_renewal = close_details is not None and close_details.scheduled_renewal
            if connected_this_attempt:
                record_websocket_disconnected(
                    "runner",
                    disconnect_error,
                    local_shutdown=local_shutdown,
                    resumed_from_suspend=woke_from_suspend,
                    scheduled_renewal=scheduled_renewal,
                )
            terminal_error = sys.exception()
            if terminal_error is not None or (
                shutdown_event is not None and shutdown_event.is_set()
            ):
                close = (
                    _CloseDetails.from_error(disconnect_error)
                    if disconnect_error is not None
                    else (close_details if close_details is not None else _CloseDetails())
                )
                with contextlib.suppress(Exception):
                    _logger.info(
                        "Runner tunnel attempt ended without retry",
                        extra=debug_event(
                            "runner_tunnel_attempt_finished",
                            session_id=runner_primary_session_id(),
                            runner_id=runner_id,
                            connection_id=connection_id,
                            attempt=attempt,
                            connected=connected_this_attempt,
                            outcome=(
                                "cancelled"
                                if isinstance(terminal_error, asyncio.CancelledError)
                                else "fatal"
                                if terminal_error is not None
                                else "graceful_shutdown"
                            ),
                            terminal_error_type=type(terminal_error).__name__
                            if terminal_error is not None
                            else None,
                            source_error_type=type(disconnect_error).__name__
                            if disconnect_error is not None
                            else None,
                            http_status=_websocket_http_status(disconnect_error)
                            if disconnect_error is not None
                            else None,
                            close_code=close.code,
                            **diagnostics.snapshot(),
                        ),
                    )
        resumed_from_suspend = woke_from_suspend
        if woke_from_suspend:
            # A wake from system suspend already aborted the live tunnel (see
            # _serve_tunnel_once's watcher). The abrupt close would otherwise
            # ride the escalating backoff; force a prompt reconnect at the base
            # delay, like a server recycle, so the session reattaches at once.
            woke_from_suspend = False
            delay_s = _INITIAL_RECONNECT_DELAY_S
            recycle = True
            retry_reason = "resumed from system suspend; reconnecting promptly"
        connection_age_s: float | None = None
        if connected_this_attempt and connect_monotonic is not None:
            disconnected_monotonic = time.monotonic()
            connection_age_s = disconnected_monotonic - connect_monotonic
        backoff_reset = (
            connection_age_s is not None and connection_age_s >= _STABLE_CONNECTION_DURATION_S
        )
        if backoff_reset:
            # The tunnel was live long enough to consider it a healthy connection.
            # Reset the backoff so accumulated failures from previous sessions do
            # not delay a reconnect after an abrupt drop (e.g. close 1006).
            delay_s = _INITIAL_RECONNECT_DELAY_S
            rate_limit_delay_s = 0.0
        auth_wait_s = (
            tunnel_auth_retry_delay_s(http_auth_rejection_streak) if auth_refused else None
        )
        rate_limited, hint_s = websocket_rate_limit_hint(disconnect_error)
        backoff_s = rate_limit_delay_s
        if rate_limited:
            rate_limit_delay_s = min(
                max(rate_limit_delay_s * 2, _RATE_LIMIT_BACKOFF_BASE_S),
                _RATE_LIMIT_BACKOFF_CAP_S,
            )
            retry_reason = f"rate limited by the server ({retry_reason})"
            in_turn = (turn_in_flight is not None and turn_in_flight()) or (
                event_dispatcher is not None and event_dispatcher.has_pending
            )
            backoff_s = (
                min(rate_limit_delay_s, _IN_TURN_RATE_LIMIT_CAP_S)
                if in_turn and hint_s is not None
                else rate_limit_delay_s
            )
            jittered = backoff_s * (1.0 + random.random()) / 2
            if hint_s is not None:
                # The hint is a floor: a repeated short hint still backs off.
                jittered = max(
                    jittered,
                    min(hint_s, _RATE_LIMIT_MAX_HINT_S)
                    * (1.0 + random.random() * _RATE_LIMIT_HINT_JITTER),
                )
        elif server_recycle:
            # A rollout retires many tunnels within the same short window;
            # spread reconnects uniformly across it instead of the ±50%
            # jitter, which clusters them into a much narrower band.
            jittered = random.uniform(_RECYCLE_RECONNECT_MIN_S, _RECYCLE_RECONNECT_MAX_S)
        elif auth_wait_s is not None:
            # Refused credentials: after the prompt refreshed retry, the slower auth backoff.
            jittered = auth_wait_s
        else:
            jittered = delay_s * (
                1.0 + random.uniform(-_RECONNECT_JITTER_FRACTION, _RECONNECT_JITTER_FRACTION)
            )
        # A clean 1000/1001 close ends the read loop without an exception, so
        # its frames come from the connection rather than from an error.
        close = (
            _CloseDetails.from_error(disconnect_error)
            if disconnect_error is not None
            else (close_details if close_details is not None else _CloseDetails())
        )
        # One row per attempt the runner retries: what ended the socket, how
        # long it lived and how long the runner waits. Fatal exits (persistent
        # auth or protocol rejection, cancellation) raise above instead.
        _logger.info(
            "runner tunnel disconnected: %s; retrying in %.2fs (jittered from %.2fs)",
            retry_reason,
            jittered,
            max(hint_s or 0.0, backoff_s) if rate_limited else delay_s,
            extra=debug_event(
                "runner_tunnel_disconnected",
                session_id=runner_primary_session_id(),
                runner_id=runner_id,
                connection_id=connection_id,
                attempt=attempt,
                connected=connected_this_attempt,
                connection_age_s=_round_seconds(connection_age_s),
                disconnect_reason=classify_disconnect_reason(
                    disconnect_error,
                    local_shutdown=local_shutdown,
                    resumed_from_suspend=resumed_from_suspend,
                    scheduled_renewal=scheduled_renewal,
                ),
                error_type=(
                    type(disconnect_error).__name__ if disconnect_error is not None else None
                ),
                close_code=close.code,
                close_reason=close.reason,
                close_rcvd_code=close.rcvd_code,
                close_sent_code=close.sent_code,
                recycle=recycle,
                backoff_reset=backoff_reset,
                delay_s=delay_s,
                retry_in_s=round(jittered, 3),
                rate_limited=rate_limited,
                retry_after_hint_s=hint_s,
                **diagnostics.snapshot(),
            ),
        )
        if connected_this_attempt:
            attempt = 0
        await asyncio.sleep(jittered)
        # Match the host tunnel (connect.py): escalate the backoff only on
        # non-recycle failures. A routine ingress recycle keeps reconnecting
        # promptly at the base delay instead of doubling toward the cap.
        if not recycle and not rate_limited:
            delay_s = min(delay_s * 2, _MAX_RECONNECT_DELAY_S)


async def _sign_in_pending(factory: Callable[[], str | None] | None) -> bool:
    """Return whether *factory*'s credential source is waiting on a sign-in.

    Read off the event loop like the factory call: the flag can wait on a lock
    the factory holds through a concurrent mint request.
    """
    if factory is None:
        return False
    try:
        return bool(await asyncio.to_thread(getattr, factory, "sign_in_pending", False))
    except Exception:  # optional status cannot prevent a tunnel upgrade.
        _logger.warning(
            "sign_in_pending read failed; continuing with the available credential",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )
        return False


def _prepare_auth_retry(factory: Callable[[], str | None] | None) -> None:
    """Reset rejected credentials without making transient failures fatal."""
    try:
        _reset_recoverable_decline(factory)
        _invalidate_auth_token_factory(factory)
    except (ValueError, OSError, ImportError):
        _logger.warning(
            "auth token invalidation failed; retrying credential lookup",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )


def _invalidate_auth_token_factory(factory: Callable[[], str | None] | None) -> bool:
    """Invalidate a host-bootstrap bearer when the factory supports it.

    :param factory: Runner token factory, or ``None``.
    :returns: ``True`` when an initial host bearer was invalidated.
    """
    invalidate = getattr(factory, "invalidate", None)
    if not callable(invalidate):
        return False
    return bool(invalidate())


def _reset_recoverable_decline(factory: Callable[[], str | None] | None) -> bool:
    """Clear a 5xx or bearer-less 401/403 mint decline after a re-auth rejection.

    Definitive 400/404 declines stay latched.

    :param factory: Runner token factory, or ``None``.
    :returns: ``True`` when a decline was cleared.
    """
    if not (
        getattr(factory, "declined_by_server_error", False)
        or getattr(factory, "declined_without_proxy_bearer", False)
    ):
        return False
    reset = getattr(factory, "reset_decline", None)
    if not callable(reset):
        return False
    reset()
    return True


async def _refresh_auth_token(
    current_token: str | None,
    factory: Callable[[], str | None] | None,
) -> str | None:
    """
    Call *factory* to obtain a fresh auth token if available.

    Falls back to *current_token* if the factory is ``None`` or
    raises an exception (transient IdP outage should not kill a
    reconnect that might still succeed with the old token).

    :param current_token: The last known bearer token (may be
        expired), e.g. ``"eyJhbGci..."``.
    :param factory: Sync callable returning a fresh token, or
        ``None`` when no refresh mechanism is configured.
    :returns: A fresh token from the factory, or *current_token*
        as fallback.
    """
    if factory is None:
        return current_token
    refresh_id = uuid.uuid4().hex
    started = time.monotonic()
    fields = {
        "credential_scope": "runner_tunnel",
        "token_refresh_id": refresh_id,
        "cached_token_present": current_token is not None,
        "factory_type": type(factory).__name__,
    }
    with contextlib.suppress(Exception):
        _logger.debug(
            "Runner tunnel token refresh started",
            extra=debug_event(
                "runner_tunnel_token_refresh_started",
                session_id=runner_primary_session_id(),
                **fields,
            ),
        )
    outcome = "raised"
    error_type = None
    try:
        fresh = await asyncio.to_thread(factory)
        if fresh is not None:
            outcome = "token_returned"
            return fresh
        outcome = "no_token_fallback"
    except (ValueError, OSError, ImportError) as exc:
        outcome = "error_fallback"
        error_type = type(exc).__name__
        _logger.warning(
            "auth token refresh failed; falling back to previous token",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )
    finally:
        pending = sys.exception()
        if isinstance(pending, asyncio.CancelledError):
            outcome = "cancelled"
        if pending is not None:
            error_type = type(pending).__name__
        elapsed_ms = round((time.monotonic() - started) * 1000)
        with contextlib.suppress(Exception):
            _logger.log(
                logging.WARNING if outcome in {"raised", "error_fallback"} else logging.DEBUG,
                "Runner tunnel token refresh finished: outcome=%s elapsed_ms=%d",
                outcome,
                elapsed_ms,
                extra=debug_event(
                    "runner_tunnel_token_refresh_finished",
                    session_id=runner_primary_session_id(),
                    **fields,
                    outcome=outcome,
                    error_type=error_type,
                    elapsed_ms=elapsed_ms,
                ),
            )
    return current_token


def _websocket_http_status(exc: BaseException) -> int | None:
    """Extract an HTTP response status from a WebSocket handshake error.

    :param exc: Exception raised while opening the WebSocket.
    :returns: HTTP status code, e.g. ``401``, or ``None`` when the
        exception is not an HTTP upgrade rejection.
    """
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    return status_code if isinstance(status_code, int) else None


def _websocket_rejection_body(exc: BaseException) -> str:
    """Return a rejected upgrade's response body as one bounded line.

    :param exc: Exception raised while opening the WebSocket.
    :returns: The decoded body with whitespace collapsed, cut to
        :data:`_REJECTION_BODY_MAX_CHARS`, or ``""`` when there is none.
    """
    raw_body = getattr(getattr(exc, "response", None), "body", None)
    if not isinstance(raw_body, bytes | bytearray):
        return ""
    body = " ".join(raw_body.decode("utf-8", "replace").split())
    if len(body) > _REJECTION_BODY_MAX_CHARS:
        body = body[:_REJECTION_BODY_MAX_CHARS] + "…"
    return body


def _websocket_auth_redirect_url(exc: BaseException) -> str | None:
    """Return the redirect target when the WebSocket upgrade bounced
    to an HTTP(S) URL the library cannot follow.

    The ``websockets`` library raises
    :class:`websockets.exceptions.InvalidURI` when it follows a
    redirect to a URL whose scheme is not ``ws`` / ``wss``. The most
    common cause in this project is an unauthenticated request to a
    Databricks App: the platform redirects to an OAuth login page
    (``https://<workspace>/oidc/oauth2/v2.0/authorize?…``) and the
    library bails out. The originating URL is preserved on the
    exception's ``uri`` attribute.

    Other ``InvalidURI`` cases (a literal ``ws://`` with a bad host,
    say) are intentionally NOT classified as auth redirects — we
    only fire on the redirect-into-http(s) pattern because it is
    the one users keep hitting and the one that benefits from a
    targeted hint instead of a generic retry.

    :param exc: Exception raised while opening the WebSocket.
    :returns: The HTTP(S) URL we were redirected to, e.g.
        ``"https://example.databricks.com/oidc/oauth2/v2.0/authorize?…"``,
        or ``None`` when *exc* is not an auth-style redirect.
    """
    if not isinstance(exc, InvalidURI):
        return None
    uri = getattr(exc, "uri", None)
    if not isinstance(uri, str):
        return None
    scheme = urlsplit(uri).scheme.lower()
    if scheme in _AUTH_REDIRECT_SCHEMES:
        return uri
    return None


async def _serve_tunnel_once(
    app: _ASGIApp,
    *,
    tunnel_url: str,
    server_url: str,
    runner_id: str,
    runner_version: str,
    auth_token: str | None = None,
    tunnel_token: str | None = None,
    on_activity: Callable[[], None] | None = None,
    report_keep_warm: Callable[[], bool] | None = None,
    shutdown_event: asyncio.Event | None = None,
    on_graceful_shutdown: Callable[[], None] | None = None,
    on_connected: Callable[[], None] | None = None,
    on_ready: Callable[[], Awaitable[None]] | None = None,
    on_resume_note: Callable[[], None] | None = None,
    direct_attach_port: int | None = None,
    direct_attach_token: str | None = None,
    connection_id: str | None = None,
    reconnect: bool = False,
    attempt: int = 1,
    disconnected_monotonic: float | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
    diagnostics: TunnelDiagnostics | None = None,
    renewal_interval_s: float | None = None,
    on_prepare_renewal: Callable[[], Awaitable[bool]] | None = None,
) -> _CloseDetails:
    """Serve one WebSocket connection until it closes.

    :param app: Runner ASGI application.
    :param tunnel_url: WebSocket URL to connect to, e.g.
        ``"ws://127.0.0.1:6767/v1/runners/runner_abc/tunnel"``.
    :param server_url: HTTP(S) server base URL the tunnel belongs to,
        e.g. ``"https://example.databricks.com/api/2.0/omnigent"``. Used
        to look up the workspace-routing header (keyed by server URL, not
        the ws tunnel URL).
    :param runner_id: Stable runner id, e.g. ``"runner_abc"``.
    :param runner_version: Runner version string for the hello
        frame, e.g. ``"0.1.0"``.
    :param auth_token: Optional bearer token for the WebSocket
        handshake.
    :param tunnel_token: Optional secret token that binds this
        WebSocket tunnel to *runner_id*.
    :param on_activity: Optional sync callback fired for real work
        frames received from the server. Ping keepalives do not
        trigger it.
    :param report_keep_warm: Optional keep-warm report attached to each pong;
        see :func:`serve_tunnel`.
    :param shutdown_event: Optional event whose set state ends the read
        loop and triggers the graceful drain (see ``_graceful_drain``).
    :param on_graceful_shutdown: Optional sync callback fired once, before
        the drain, to enqueue end-of-stream sentinels onto session streams.
    :param on_connected: Optional sync callback fired once the WS
        upgrade is accepted. ``serve_tunnel`` uses it to distinguish a
        runner that has authenticated from one that never has.
    :param on_ready: Optional async callback fired after the hello frame is
        sent. ``serve_tunnel`` uses it to run reconnect work only after the
        new server connection is ready.
    :param on_resume_note: Optional sync callback fired when a wake from
        system suspend is detected on this connection (just before the dead
        socket is aborted). ``serve_tunnel`` uses it to force a prompt
        reconnect instead of the escalating backoff.
    :param connection_id: Identifier for this connection attempt, sent in
        the hello frame and stamped on both ends' tunnel rows so one
        socket's runner and server records join. Minted here when absent.
    :param reconnect: Whether this process already had a connection
        accepted; separates a reconnect from a fresh runner process.
    :param attempt: Ordinal of this attempt within the reconnect streak.
    :param disconnected_monotonic: ``time.monotonic()`` when the previous
        connection ended, or ``None``. The gap to this connect is the
        outage the server saw.
    :param diagnostics: This attempt's observations, retained for disconnect logging.
    :param renewal_interval_s: Connection age for proactive renewal; ``None``
        disables it. Jitter only shortens this interval.
    :param on_prepare_renewal: Prepare credentials while the old socket works;
        ``False`` defers renewal without interrupting its traffic.
    :returns: The close details the connection retained once it ended.
    """
    import websockets

    dispatch_tasks: dict[str, asyncio.Task[None]] = {}
    passive_dispatch_tasks: set[asyncio.Task[None]] = set()
    ws_channels: dict[str, _RunnerWSChannel] = {}
    # Requests whose body is still arriving as chunks; they die with the connection.
    pending_bodies: dict[str, PendingRequestBody] = {}
    # Identify as a first-party client so the server's WebSocket origin
    # guard (CSWSH protection) allows the handshake — this runner is not a
    # browser and would otherwise rely on the permissive missing-origin
    # branch.
    # Pair the bearer with the workspace-routing header: the handshake must
    # name the workspace or it routes to the account. Both empty for
    # single-workspace hosts / local unauthenticated runs.
    from omnigent.cli_auth import databricks_request_headers
    from omnigent.telemetry.request_headers import pop_client_user_agent

    headers: dict[str, str] = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
    # Co-locate this runner's tunnel with its host's on one server replica: the
    # host injects its id at launch. Absent for CLI-local runners (no host), and
    # the builder only emits the routing header on a host-sharded deployment.
    host_id = os.environ.get(RUNNER_SLICE_KEY_ENV_VAR)
    headers.update(
        databricks_request_headers(server_url, bearer_token=auth_token, host_id=host_id)
    )
    if tunnel_token:
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = tunnel_token
    # websockets adds its own User-Agent on top of additional_headers; send only ours.
    user_agent = pop_client_user_agent(headers)
    # Verifying SSL context from a real CA bundle for wss:// — a bare default
    # context loads zero roots on uv / python-build-standalone Pythons (no
    # OpenSSL default cert path). Local runners use ws:// and pass ssl=None.
    ssl_ctx = client_ssl_context() if tunnel_url.startswith("wss://") else None
    # A graceful-shutdown-capable tunnel needs a close timeout sized for a
    # real remote round-trip: completing the close handshake is what confirms
    # the server read our end-of-stream frames. A tunnel without a shutdown
    # event (unit tests) keeps the snappy default. The larger timeout does not
    # slow normal reconnects — those are server-initiated closes where our
    # own close() is already a no-op.
    close_timeout = (
        _GRACEFUL_SHUTDOWN_CLOSE_TIMEOUT_S
        if shutdown_event is not None
        else _RUNNER_TUNNEL_CLOSE_TIMEOUT_S
    )
    connection_id = connection_id or uuid.uuid4().hex
    diagnostics = diagnostics or TunnelDiagnostics()
    diagnostics.settings["tunnel_side"] = "runner"

    def _report_diagnostics() -> None:
        _logger.warning(
            "Runner %s tunnel scheduling or send delay",
            runner_id,
            extra=debug_event(
                "runner_tunnel_health",
                session_id=runner_primary_session_id(),
                runner_id=runner_id,
                connection_id=connection_id,
                **diagnostics.snapshot(),
            ),
        )

    # Open the CONNECT tunnel (see omnigent.util.ws_proxy) immediately before
    # handing its socket to websockets, symmetric with the host tunnel.
    proxy_url = ws_env_proxy_url(tunnel_url)
    proxy_sock: socket.socket | None = None
    if proxy_url is not None:
        _logger.info(
            "Connecting runner tunnel via CONNECT proxy %s",
            redact_proxy_url(proxy_url),
            extra={"session_id": runner_primary_session_id()},
        )
        try:
            proxy_sock = await open_proxy_connect_socket(
                proxy_url, tunnel_url, timeout=_PROXY_CONNECT_TIMEOUT_S
            )
        except OSError as exc:
            # Fall back to a direct dial when the proxy cannot reach the server.
            _logger.warning(
                "CONNECT proxy failed (%s); connecting runner tunnel directly",
                exc,
                extra={"session_id": runner_primary_session_id()},
            )
    async with contextlib.AsyncExitStack() as stack:
        try:
            ws = await stack.enter_async_context(
                websockets.connect(
                    tunnel_url,
                    additional_headers=headers,
                    user_agent_header=user_agent,
                    open_timeout=_RUNNER_TUNNEL_OPEN_TIMEOUT_S,
                    close_timeout=close_timeout,
                    max_size=RUNNER_TUNNEL_MAX_MESSAGE_BYTES,
                    ssl=ssl_ctx,
                    # Pre-connected through the mandatory egress proxy (None dials
                    # direct); TLS for wss:// is layered on top by connect().
                    sock=proxy_sock,
                    # Keepalive aligned to the server's 90 s app-level budget (the 20 s
                    # library default drops a busy-but-healthy tunnel). Application
                    # silence below also detects proxies answering PINGs.
                    ping_interval=TUNNEL_KEEPALIVE_PING_INTERVAL_S,
                    ping_timeout=TUNNEL_KEEPALIVE_PING_TIMEOUT_S,
                )
            )
        except BaseException:
            # Close the proxied socket on any connect failure; closing it again
            # after the event loop has adopted it is harmless.
            if proxy_sock is not None:
                with contextlib.suppress(OSError):
                    proxy_sock.close()
            raise
        await stack.enter_async_context(
            diagnostics.monitoring(_report_diagnostics, connection_id=connection_id)
        )
        diagnostics.settings.update(
            app_silence_timeout_s=RUNNER_TUNNEL_SILENCE_TIMEOUT_S,
            protocol_ping_interval_s=getattr(ws, "ping_interval", None),
            protocol_ping_timeout_s=getattr(ws, "ping_timeout", None),
            protocol_keepalive_source="websockets_connection",
        )
        connected_at = time.monotonic()

        async def send_text(data: str) -> None:
            await diagnostics.send(ws.send, data)

        def is_tunnel_open() -> bool:
            return ws.state is State.OPEN

        async def receive_and_handle_frame() -> None:
            raw = await ws.recv()
            if shutdown_event is not None and shutdown_event.is_set():
                return
            await _handle_tunnel_frame(
                app,
                raw,
                send_text,
                dispatch_tasks,
                ws_channels,
                on_activity=on_activity,
                report_keep_warm=report_keep_warm,
                event_dispatcher=event_dispatcher,
                diagnostics=diagnostics,
                passive_dispatch_tasks=passive_dispatch_tasks,
                is_tunnel_open=is_tunnel_open,
                pending_bodies=pending_bodies,
            )

        async def receive_frame() -> None:
            """Bound the read and inline pong with one elapsed ownership deadline."""
            started = asyncio.get_running_loop().time()
            silence_timeout = RUNNER_TUNNEL_SILENCE_TIMEOUT_S
            operation = asyncio.create_task(receive_and_handle_frame())
            try:
                while True:
                    diagnostics.settings["app_silence_timeout_s"] = silence_timeout
                    done, _pending = await asyncio.wait(
                        {operation},
                        timeout=max(
                            0.0, started + silence_timeout - asyncio.get_running_loop().time()
                        ),
                    )
                    if done:
                        operation.result()
                        return
                    # Only event subscriptions are known to detach safely;
                    # extend the same operation without cancelling a pending pong.
                    if silence_timeout < _RUNNER_TUNNEL_REQUEST_SILENCE_TIMEOUT_S and (
                        any(
                            not task.done() and task not in passive_dispatch_tasks
                            for task in dispatch_tasks.values()
                        )
                        or any(
                            channel.task is None or not channel.task.done()
                            for channel in ws_channels.values()
                        )
                    ):
                        silence_timeout = _RUNNER_TUNNEL_REQUEST_SILENCE_TIMEOUT_S
                        continue
                    if shutdown_event is None or not shutdown_event.is_set():
                        _logger.warning(
                            "Runner %s made no server-frame progress for %.0fs; reconnecting",
                            runner_id,
                            silence_timeout,
                            extra=debug_event(
                                "runner_server_silence_timeout",
                                session_id=runner_primary_session_id(),
                                runner_id=runner_id,
                                connection_id=connection_id,
                                silence_timeout_s=silence_timeout,
                                **diagnostics.snapshot(),
                            ),
                        )
                        transport = getattr(ws, "transport", None)
                        if transport is not None:
                            with contextlib.suppress(Exception):
                                transport.abort()
                    raise ConnectionError("server application ping timeout; reconnecting")
            finally:
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)

        if on_connected is not None:
            on_connected()
        downtime_s = (
            None if disconnected_monotonic is None else time.monotonic() - disconnected_monotonic
        )
        from omnigent.inner._proc import process_age_ms

        # Spawn-to-connected time of a fresh runner (fork or exec included).
        first_connect_age_ms = None if reconnect else process_age_ms()
        await _send_hello(
            send_text,
            runner_version,
            app=app,
            direct_attach_port=direct_attach_port,
            direct_attach_token=direct_attach_token,
            connection_id=connection_id,
            event_dispatcher=event_dispatcher,
            process_age_ms=first_connect_age_ms,
        )
        if event_dispatcher is not None:
            event_dispatcher.connected(send_text)
        # Recovery can await work sent through this tunnel, including when
        # events use HTTP. Keep receiving requests and pings while it runs.
        reconnect_task = asyncio.ensure_future(on_ready()) if on_ready is not None else None
        _logger.info(
            "runner %s connected to %s",
            runner_id,
            tunnel_url,
            extra=debug_event(
                "runner_connected",
                session_id=runner_primary_session_id(),
                runner_id=runner_id,
                stage="runner_connect",
                connection_id=connection_id,
                reconnect=reconnect,
                attempt=attempt,
                downtime_s=_round_seconds(downtime_s),
                process_age_ms=first_connect_age_ms,
                pid=os.getpid(),
                **diagnostics.snapshot(),
            ),
        )

        def _on_resume_from_suspend(gap_s: float) -> None:
            # Wake from system suspend: this socket is now half-open (the server
            # already dropped it), so abort it to make the read below raise at
            # once instead of waiting out the ~90s keepalive timeout;
            # serve_tunnel then reconnects promptly. Skip during a graceful
            # idle-reaper drain — aborting mid-drain would turn the clean
            # end-of-stream close into an abrupt runner_disconnected.
            if shutdown_event is not None and shutdown_event.is_set():
                return
            _logger.info(
                "runner %s resumed from suspend (~%.0fs); dropping tunnel to reconnect",
                runner_id,
                gap_s,
                extra={"session_id": runner_primary_session_id()},
            )
            if on_resume_note is not None:
                on_resume_note()
            transport = getattr(ws, "transport", None)
            if transport is not None:
                with contextlib.suppress(Exception):
                    transport.abort()

        suspend_task = asyncio.create_task(
            watch_for_resume(_on_resume_from_suspend),
            name=f"runner-suspend-watch:{runner_id}",
        )

        renewal_requested = False

        async def _renew_connection() -> None:
            nonlocal renewal_requested
            assert renewal_interval_s is not None and on_prepare_renewal is not None
            delay = _tunnel_renewal_delay_s(renewal_interval_s)
            await asyncio.sleep(max(0.0, connected_at + delay - time.monotonic()))
            while shutdown_event is None or not shutdown_event.is_set():
                if await on_prepare_renewal():
                    if shutdown_event is not None and shutdown_event.is_set():
                        return
                    _logger.info(
                        "renewing runner tunnel before its maximum lifetime",
                        extra=debug_event(
                            "runner_tunnel_renewal_started",
                            session_id=runner_primary_session_id(),
                            runner_id=runner_id,
                            connection_id=connection_id,
                            connection_age_s=_round_seconds(time.monotonic() - connected_at),
                        ),
                    )
                    # A transport recycle must not invoke the idle-shutdown hook,
                    # which finishes session streams and stops reconnecting.
                    renewal_requested = True
                    await ws.close(code=1001, reason=_TUNNEL_RENEWAL_REASON)
                    return
                await asyncio.sleep(_TUNNEL_RENEWAL_RETRY_S)

        renewal_task = (
            asyncio.create_task(_renew_connection(), name=f"runner-tunnel-renewal:{runner_id}")
            if renewal_interval_s is not None and on_prepare_renewal is not None
            else None
        )
        try:
            if shutdown_event is None:
                while True:
                    try:
                        await receive_frame()
                    except ConnectionClosedOK as exc:
                        # The server echoes our renewal 1001; it is not a recycle.
                        if (
                            not renewal_requested
                            and _websocket_close_code(exc) in _TUNNEL_RECYCLE_CLOSE_CODES
                        ):
                            # A server recycle (e.g. 1001) must reach
                            # serve_tunnel's handler for the spread-jitter
                            # reconnect, not end quietly like an ordinary
                            # clean close.
                            raise
                        break
            else:
                # Race reads against the shutdown signal. When it fires,
                # gracefully drain in-flight streams and close the socket so
                # the server sees a clean end-of-stream, not an abrupt drop.
                shutdown_wait = asyncio.create_task(shutdown_event.wait())
                recv_task: asyncio.Task[None] | None = None
                try:
                    while True:
                        recv_task = asyncio.create_task(receive_frame())
                        done, _pending = await asyncio.wait(
                            {recv_task, shutdown_wait},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if shutdown_wait in done:
                            # Shutdown wins the race even if a frame landed on the
                            # same tick: that last frame is dropped. Acceptable —
                            # this only runs on idle-reaper teardown, and a
                            # host-bound session replays/relaunches on the next
                            # message. Cancel the pending read and await it so the
                            # cancellation settles (and its error is retrieved)
                            # before we drain and close.
                            recv_task.cancel()
                            try:
                                await recv_task
                            except asyncio.CancelledError:
                                # Normal: the pending read was cancelled.
                                pass
                            except (WebSocketException, ConnectionError):
                                # recv() had already failed with a close on the
                                # same tick as the shutdown signal. We still
                                # drain + close (below) so the exit stays quiet,
                                # but the socket may already be dead — meaning
                                # the [DONE] frames won't reach the server and it
                                # will see a disconnect. Log at debug so that is
                                # diagnosable without disturbing the quiet UX.
                                _logger.debug(
                                    "recv failed while settling cancelled read "
                                    "during graceful shutdown of runner %s",
                                    runner_id,
                                    exc_info=True,
                                    extra={"session_id": runner_primary_session_id()},
                                )
                            await _graceful_drain(
                                dispatch_tasks,
                                on_graceful_shutdown,
                            )
                            # Only idle exits (idle watchdog, or a hung-up host's
                            # finished work) set shutdown_event: attest no active work.
                            await ws.close(code=1000, reason=RUNNER_IDLE_SHUTDOWN_CLOSE_REASON)
                            break
                        try:
                            recv_task.result()
                        except ConnectionClosedOK as exc:
                            # Normal close (1000/1005) mirrors the plain
                            # ``ws.recv()`` loop above: ends silently unless
                            # the code is a server recycle (e.g. 1001), which
                            # must reach serve_tunnel's handler instead.
                            if (
                                not renewal_requested
                                and _websocket_close_code(exc) in _TUNNEL_RECYCLE_CLOSE_CODES
                            ):
                                raise
                            break
                finally:
                    if recv_task is not None:
                        recv_task.cancel()
                        await asyncio.gather(recv_task, return_exceptions=True)
                    shutdown_wait.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await shutdown_wait
        finally:
            diagnostics.freeze()
            if isinstance(sys.exception(), asyncio.CancelledError):
                # A stop cancels the attempt. Still send the close frame, but don't
                # wait out a proxy that holds the TCP connection open afterwards.
                ws.close_timeout = _RUNNER_TUNNEL_CLOSE_TIMEOUT_S
            if renewal_task is not None:
                renewal_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await renewal_task
            if event_dispatcher is not None:
                event_dispatcher.disconnected()
            if reconnect_task is not None:
                reconnect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reconnect_task
            suspend_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await suspend_task
            await _cancel_dispatch_tasks(dispatch_tasks)
            await _cancel_ws_channels(ws_channels)
            pending_bodies.clear()
    # Read after the context closed the socket: a clean 1000/1001 close ends
    # the iteration without an exception, and only the connection knows its frames.
    details = _CloseDetails.from_connection(ws)
    return replace(details, scheduled_renewal=True) if renewal_requested else details


async def _graceful_drain(
    dispatch_tasks: dict[str, asyncio.Task[None]],
    on_graceful_shutdown: Callable[[], None] | None,
) -> None:
    """Flush in-flight streams so the connection can close cleanly.

    Called when a graceful shutdown is requested (idle reaper). The sequence:

    1. Fire ``on_graceful_shutdown`` to enqueue the end-of-stream sentinel
       onto every open ``GET /stream`` — that is what lets the long-lived
       relay dispatch tasks emit ``[DONE]`` and finish instead of blocking
       on their queues forever.
    2. Await the dispatch tasks so those ``[DONE]``/``ResponseEnd`` frames are
       actually handed to ``ws.send`` (bounded — a wedged stream is left for
       the caller's ``_cancel_dispatch_tasks`` so it can't hang shutdown).

    The caller then closes the socket with a normal close handshake carrying
    :data:`RUNNER_IDLE_SHUTDOWN_CLOSE_REASON`. The handshake completing is the
    confirmation the server read our frames (WebSocket/TCP ordering), which is
    what turns an abrupt ``runner_disconnected`` drop into a clean
    end-of-stream on the server relay. Tunneled-WS channels (browser terminal
    attaches) are not flushed here — they carry no session-status signal and
    are torn down by the caller's ``_cancel_ws_channels``.

    :param dispatch_tasks: In-flight request/stream dispatch tasks.
    :param on_graceful_shutdown: Sync callback that enqueues the sentinels;
        ``None`` skips the flush (nothing to drain).
    :returns: None.
    """
    if on_graceful_shutdown is not None:
        try:
            on_graceful_shutdown()
        except Exception:
            # A drain-hook error must not abort shutdown.
            _logger.exception(
                "on_graceful_shutdown callback failed",
                extra={"session_id": runner_primary_session_id()},
            )
    if dispatch_tasks:
        # Wait for the streams to drain the sentinel and emit their end frames.
        # Bounded: a stream that never finishes must not wedge shutdown — the
        # trailing _cancel_dispatch_tasks in the caller cleans up any laggard.
        _done, pending = await asyncio.wait(
            set(dispatch_tasks.values()),
            timeout=_GRACEFUL_SHUTDOWN_DRAIN_TIMEOUT_S,
        )
        if pending:
            _logger.warning(
                "graceful shutdown: %d dispatch task(s) did not drain in %.1fs; closing anyway",
                len(pending),
                _GRACEFUL_SHUTDOWN_DRAIN_TIMEOUT_S,
                extra={"session_id": runner_primary_session_id()},
            )


_UPLOAD_HELLO_PROBE_TIMEOUT_S = 5.0


@dataclass
class _UploadHelloCapability:
    manager: object
    lifecycle: asyncio.Task[None]
    session_id: str
    supported: bool = False
    failed: bool = False
    probe: asyncio.Task[None] | None = None


def _start_workspace_upload_hello_probe(app: _ASGIApp) -> None:
    """Own the optional hello probe for the started upload manager's lifetime."""
    from fastapi import FastAPI

    from omnigent.runner.workspace_upload import UploadManager

    if not isinstance(app, FastAPI):
        return
    manager = getattr(app.state, "workspace_uploads", None)
    previous = getattr(app.state, "workspace_upload_hello_capability", None)
    session_id = runner_primary_session_id()
    lifecycle = manager.task if isinstance(manager, UploadManager) else None
    if isinstance(previous, _UploadHelloCapability):
        if (
            previous.manager is manager
            and previous.lifecycle is lifecycle
            and previous.session_id == session_id
            and isinstance(manager, UploadManager)
            and lifecycle is not None
            and not lifecycle.done()
            and not manager.stopping
        ):
            if previous.failed and previous.probe is not None and previous.probe.done():
                previous.failed = False
                previous.probe = asyncio.create_task(
                    _probe_workspace_upload_hello(manager, previous),
                    name="workspace-upload-hello-probe",
                )
            return
        previous.supported = False
        if previous.probe is not None:
            previous.probe.cancel()
    app.state.workspace_upload_hello_capability = None
    if (
        not isinstance(manager, UploadManager)
        or lifecycle is None
        or lifecycle.done()
        or manager.stopping
        or session_id is None
    ):
        return
    state = _UploadHelloCapability(manager, lifecycle, session_id)
    app.state.workspace_upload_hello_capability = state

    def stopped(_task: asyncio.Task[None]) -> None:
        state.supported = False
        if state.probe is not None:
            state.probe.cancel()

    lifecycle.add_done_callback(stopped)
    state.probe = asyncio.create_task(
        _probe_workspace_upload_hello(manager, state), name="workspace-upload-hello-probe"
    )


async def _probe_workspace_upload_hello(manager: object, state: _UploadHelloCapability) -> None:
    from omnigent.entities import DEFAULT_ENVIRONMENT_ID
    from omnigent.inner.os_env import CallerProcessOSEnvironment
    from omnigent.inner.os_env_upload import UploadHelperClient, upload_support_reason
    from omnigent.runner.workspace_upload import UploadManager

    client = None
    supported = False
    try:
        if not isinstance(manager, UploadManager):
            return
        async with asyncio.timeout(_UPLOAD_HELLO_PROBE_TIMEOUT_S):
            env = await manager.resolve_environment(state.session_id, DEFAULT_ENVIRONMENT_ID)
            if not isinstance(env, CallerProcessOSEnvironment) or upload_support_reason():
                return
            client = UploadHelperClient(env)
            result = await asyncio.to_thread(
                client.call, {"op": "probe"}, timeout_s=_UPLOAD_HELLO_PROBE_TIMEOUT_S
            )
            raw_upload = result.get("raw_upload")
            # Reconnect retries transient helper failures; definitive rejection stays cached.
            state.failed = result.get("code") in ("busy", "timeout", "gone")
            supported = "error" not in result and "code" not in result and raw_upload is True
    except Exception:  # optional upload probing must never abort hello
        supported = False
        state.failed = True
        _logger.warning("Workspace upload hello probe unavailable", exc_info=True)
    finally:
        if client is not None:
            try:
                client.interrupt()
                async with asyncio.timeout(_UPLOAD_HELLO_PROBE_TIMEOUT_S):
                    await asyncio.to_thread(client.close)
            except Exception:  # optional probe cleanup must never abort hello
                supported = False
                state.failed = True
                _logger.warning("Workspace upload hello probe cleanup unavailable", exc_info=True)
    state.supported = (
        supported and not state.lifecycle.done() and not getattr(manager, "stopping", True)
    )


async def _send_hello(
    send_text: Callable[[str], Awaitable[None]],
    runner_version: str,
    *,
    app: _ASGIApp | None = None,
    direct_attach_port: int | None = None,
    direct_attach_token: str | None = None,
    connection_id: str | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
    process_age_ms: int | None = None,
) -> None:
    """Send the runner's opening hello frame.

    :param send_text: Async WebSocket text sender.
    :param runner_version: Runner version string for the hello
        frame, e.g. ``"0.1.0"``.
    :param direct_attach_port: Loopback port of the runner's direct
        terminal-attach listener, advertised to the server so it can
        hand browsers a same-machine attach URL. ``None`` when the
        listener is not running.
    :param direct_attach_token: Bearer token guarding that listener;
        travels only alongside *direct_attach_port*.
    :param connection_id: Runner-minted id for this connection attempt,
        echoed on both ends' debug-log rows.
    :param process_age_ms: This process's age on its first connection, e.g.
        ``850``; ``None`` on a reconnect.
    :returns: None.
    """
    # Signal host-side telemetry opt-out to the server so it can honour
    # it on a best-effort basis when emitting session events.
    _tel_opt_out = False
    try:
        from omnigent.telemetry.client import is_disabled as _tel_disabled

        _tel_opt_out = _tel_disabled()
    except Exception:  # noqa: BLE001 — telemetry errors must not abort hello
        pass

    from fastapi import FastAPI

    from omnigent.factory.connection_deliveries import CAP_CONNECTION_DELIVERY_NOTICE
    from omnigent.harnesses.codex_native.side_chat import CAP_SIDE_CHAT_SETTINGS
    from omnigent.host.frames import CAP_CODEX_SIDE_CHAT_RESUME, CAP_MCP_REGISTRY, CAP_TCP_EGRESS
    from omnigent.inner.native_attachments import (
        CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
        CAP_FILESYSTEM_ATTACHMENTS,
    )
    from omnigent.runner.background_titles.service import CAP_LONG_BACKGROUND_TITLE_INSTRUCTIONS
    from omnigent.runner.workspace_upload import WORKSPACE_UPLOAD_CAPABILITY
    from omnigent.runtime.project_instructions_notice import CAP_PROJECT_INSTRUCTION_REFRESH

    if app is not None:
        _start_workspace_upload_hello_probe(app)
    state = (
        getattr(app.state, "workspace_upload_hello_capability", None)
        if isinstance(app, FastAPI)
        else None
    )
    if isinstance(state, _UploadHelloCapability) and state.probe is not None:
        if not state.probe.done():
            # Wait for readiness without cancelling or joining stalled helper cleanup.
            await asyncio.wait({state.probe}, timeout=_UPLOAD_HELLO_PROBE_TIMEOUT_S)
    upload_supported = (
        isinstance(app, FastAPI)
        and isinstance(state, _UploadHelloCapability)
        and state.supported
        and state.manager is getattr(app.state, "workspace_uploads", None)
        and not state.lifecycle.done()
        and getattr(state.manager, "task", None) is state.lifecycle
        and not getattr(state.manager, "stopping", True)
        and state.session_id == runner_primary_session_id()
    )

    await send_text(
        encode_frame(
            HelloFrame(
                runner_version=runner_version,
                frame_protocol_version=1,
                capabilities=[
                    CAP_NATIVE_STREAM_RECOVERY,
                    CAP_REQUEST_BODY_CHUNKS,
                    CAP_FILESYSTEM_ATTACHMENTS,
                    CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
                    CAP_MCP_REGISTRY,
                    CAP_TCP_EGRESS,
                    CAP_SIDE_CHAT_SETTINGS,
                    CAP_CODEX_SIDE_CHAT_RESUME,
                    CAP_LONG_BACKGROUND_TITLE_INSTRUCTIONS,
                    CAP_PROJECT_INSTRUCTION_REFRESH,
                    CAP_CONNECTION_DELIVERY_NOTICE,
                    BINARY_REQUEST_BODY_CAPABILITY,
                    *([WORKSPACE_UPLOAD_CAPABILITY] if upload_supported else []),
                    *([EVENT_INGEST_CAPABILITY] if event_dispatcher is not None else []),
                ],
                telemetry_opt_out=_tel_opt_out,
                direct_attach_port=direct_attach_port,
                direct_attach_token=direct_attach_token,
                connection_id=connection_id,
                process_age_ms=process_age_ms,
                harnesses=[
                    "claude-native",
                    "claude-sdk",
                    "codex",
                    "openai-agents",
                    "open-responses",
                    "pi",
                ],
                envs=["os_sandbox"],
            )
        )
    )


async def _handle_tunnel_frame(
    app: _ASGIApp,
    raw: str | bytes,
    send_text: Callable[[str], Awaitable[None]],
    dispatch_tasks: dict[str, asyncio.Task[None]],
    ws_channels: dict[str, _RunnerWSChannel],
    *,
    on_activity: Callable[[], None] | None = None,
    report_keep_warm: Callable[[], bool] | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
    diagnostics: TunnelDiagnostics | None = None,
    is_tunnel_open: Callable[[], bool] | None = None,
    passive_dispatch_tasks: set[asyncio.Task[None]] | None = None,
    pending_bodies: dict[str, PendingRequestBody] | None = None,
) -> None:
    """Handle one server-to-runner tunnel frame.

    Malformed frames are logged; binary envelopes with a recoverable
    request id also receive an HTTP 400 response.

    :param app: Runner ASGI application.
    :param raw: Raw WebSocket message from the server.
    :param send_text: Async WebSocket text sender.
    :param dispatch_tasks: Mutable request-id-to-task map.
    :param ws_channels: Mutable channel-id to runner-side WS channel
        state map.
    :param on_activity: Optional sync callback fired for non-ping
        frames that represent real runner work.
    :param report_keep_warm: Optional keep-warm report attached to each pong;
        see :func:`serve_tunnel`.
    :param diagnostics: Connection-local application frame and heartbeat observations.
    :param is_tunnel_open: Optional live socket-state check for cancellation acknowledgements.
    :param passive_dispatch_tasks: Connection-owned subscriptions that can safely reconnect.
    :param pending_bodies: Connection-owned requests waiting for their body chunks;
        ``None`` when this connection doesn't accept chunked bodies.
    :returns: None.
    """
    if diagnostics is not None:
        diagnostics.frame_received()
    if isinstance(raw, bytes) and pending_bodies is not None:
        chunk = decode_body_chunk(raw)
        if chunk is not None:
            await _receive_body_chunk(app, chunk, send_text, dispatch_tasks, pending_bodies)
            return
    raw_body = None
    try:
        if isinstance(raw, bytes) and not raw.startswith(b"{"):
            frame, raw_body = decode_binary_request(raw)
        else:
            # A JSON frame sent as a binary message still decodes as text, as before.
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            frame = decode_frame(text)
    except BinaryRequestError as exc:
        _logger.warning(
            "runner received malformed binary request: %s",
            exc,
            extra={"session_id": runner_primary_session_id()},
        )
        if exc.request_id is not None:
            await send_text(encode_frame(ResponseHeadFrame(id=exc.request_id, status=400)))
            await send_text(encode_frame(ResponseEndFrame(id=exc.request_id)))
        return
    except ValueError as exc:
        _logger.warning(
            "runner received malformed tunnel frame; dropping: %s",
            exc,
            extra={"session_id": runner_primary_session_id()},
        )
        return
    if isinstance(frame, EventReadyFrame):
        if event_dispatcher is not None:
            event_dispatcher.ready(send_text)
    elif isinstance(frame, EventAckFrame):
        if event_dispatcher is not None:
            event_dispatcher.acknowledge(frame)
    elif isinstance(frame, PingFrame):
        if diagnostics is not None:
            diagnostics.app_ping_received()
        keep_warm = _keep_warm_for_pong(report_keep_warm)
        await send_text(encode_frame(PongFrame(ts=frame.ts, keep_warm=keep_warm)))
        if diagnostics is not None:
            diagnostics.app_pong_sent()
    elif isinstance(frame, RequestFrame):
        if on_activity is not None:
            on_activity()
        if frame.encoding == CHUNKED_BODY_ENCODING:
            await _expect_body_chunks(app, frame, send_text, dispatch_tasks, pending_bodies)
            return
        task = _start_dispatch(
            app, frame, send_text, dispatch_tasks, raw_body=raw_body, is_tunnel_open=is_tunnel_open
        )
        path = frame.path.split("?", 1)[0].split("/")
        if (
            passive_dispatch_tasks is not None
            and frame.method == "GET"
            and len(path) == 5
            and path[:3] == ["", "v1", "sessions"]
            and path[3]
            and path[4] == "stream"
        ):
            passive_dispatch_tasks.add(task)
            task.add_done_callback(passive_dispatch_tasks.discard)
    elif isinstance(frame, RequestCancelFrame):
        if on_activity is not None:
            on_activity()
        if pending_bodies is not None:
            # Cancelled before its body was complete: drop what arrived.
            pending_bodies.pop(frame.id, None)
        dispatch_task = dispatch_tasks.get(frame.id)
        if dispatch_task is not None:
            # Let a newly queued dispatch enter its cancellation/terminal handler first.
            asyncio.get_running_loop().call_soon(_cancel_request_dispatch, dispatch_task)
    elif isinstance(frame, WSOpenFrame):
        if on_activity is not None:
            on_activity()
        opened_channel = _RunnerWSChannel(ch_id=frame.ch_id, send_text=send_text)
        ws_channels[frame.ch_id] = opened_channel
        opened_channel.task = asyncio.create_task(
            _dispatch_ws_via_asgi(app, frame, opened_channel),
            name=f"ws-tunnel-attach:{frame.ch_id}",
        )
        opened_channel.task.add_done_callback(_forget_ws_channel(ws_channels, frame.ch_id))
    elif isinstance(frame, WSFrame):
        if on_activity is not None:
            on_activity()
        active_channel = ws_channels.get(frame.ch_id)
        if active_channel is None:
            _logger.debug(
                "runner: dropping ws.frame for unknown ch_id %r",
                frame.ch_id,
                extra={"session_id": runner_primary_session_id()},
            )
            return
        if frame.encoding == "utf-8":
            active_channel.inbound.put_nowait(("text", frame.data))
        elif frame.encoding == "base64":
            try:
                decoded = base64.b64decode(frame.data, validate=True)
            except (binascii.Error, ValueError):
                _logger.warning(
                    "runner: dropping ws.frame with malformed base64 on ch_id %r",
                    frame.ch_id,
                    extra={"session_id": runner_primary_session_id()},
                )
                return
            active_channel.inbound.put_nowait(("bytes", decoded))
        else:
            _logger.warning(
                "runner: dropping ws.frame with unknown encoding %r",
                frame.encoding,
                extra={"session_id": runner_primary_session_id()},
            )
    elif isinstance(frame, WSCloseFrame):
        if on_activity is not None:
            on_activity()
        closing_channel = ws_channels.get(frame.ch_id)
        if closing_channel is None:
            return
        closing_channel.inbound.put_nowait(("close", (frame.code, frame.reason)))


def _keep_warm_for_pong(report_keep_warm: Callable[[], bool] | None) -> bool | None:
    """Return the pong's ``keep_warm`` report; ``None`` if the runner does not report.

    A failing callback reports ``True``: keeping a sandbox warm for one extra
    interval is cheaper than letting an in-use one stop.

    :param report_keep_warm: The runner's keep-warm callback, if any.
    :returns: The value for the next pong's ``keep_warm``.
    """
    if report_keep_warm is None:
        return None
    try:
        return bool(report_keep_warm())
    except Exception:  # a keep-warm report must never break the pong
        _logger.debug("runner keep-warm report failed; reporting True", exc_info=True)
        return True


async def _cancel_dispatch_tasks(dispatch_tasks: dict[str, asyncio.Task[None]]) -> None:
    """Cancel all active request dispatch tasks.

    :param dispatch_tasks: Mutable request-id-to-task map.
    :returns: None.
    """
    for task in dispatch_tasks.values():
        task.cancel()
    await asyncio.gather(*dispatch_tasks.values(), return_exceptions=True)


class _RunnerWSChannel:
    """Per-channel state on the runner side of a tunneled WS attach.

    Holds the inbound queue that the tunnel-receive task pushes
    onto, plus a back-pointer to the dispatch task so the cancel
    path can stop the ASGI WS dispatch when the tunnel disconnects.
    """

    def __init__(
        self,
        *,
        ch_id: str,
        send_text: Callable[[str], Awaitable[None]],
    ) -> None:
        self.ch_id = ch_id
        self.send_text = send_text
        # Items pushed by ``_handle_tunnel_frame``:
        #   ("text", str)             — server-to-runner text frame
        #   ("bytes", bytes)          — server-to-runner binary frame
        #   ("close", (code, reason)) — server-to-runner ws.close
        self.inbound: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
        self.task: asyncio.Task[None] | None = None
        # Set once the runner-side ASGI app has accepted the WS
        # handshake. Used to know whether we still need to surface
        # a close as 1006-style abort or whether a clean close is
        # appropriate.
        self.accepted = False


async def _dispatch_ws_via_asgi(
    app: _ASGIApp,
    frame: WSOpenFrame,
    channel: _RunnerWSChannel,
) -> None:
    """Run a tunneled WS attach through the runner's ASGI app.

    Translates between channel inbound items and ASGI websocket
    receive/send events, and frames runner-side WS sends back as
    ``ws.frame`` / ``ws.close`` over the tunnel.

    :param app: Runner ASGI application.
    :param frame: The ``ws.open`` that triggered this dispatch.
    :param channel: Per-channel state for the receive side.
    """
    scope: Scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": frame.path,
        "raw_path": frame.path.encode("utf-8"),
        "query_string": frame.query_string.encode("utf-8"),
        "headers": [],
        "client": ("tunnel", 0),
        "server": ("runner", 0),
        "root_path": "",
        "subprotocols": [],
    }

    # First receive() must return websocket.connect per ASGI WS spec.
    connect_event_consumed = False
    close_seen: tuple[int, str] | None = None

    async def receive() -> Message:
        nonlocal connect_event_consumed, close_seen
        if not connect_event_consumed:
            connect_event_consumed = True
            return {"type": "websocket.connect"}
        if close_seen is not None:
            # The peer already closed; surface a disconnect to the app.
            return {"type": "websocket.disconnect", "code": close_seen[0]}
        item = await channel.inbound.get()
        tag = item[0]
        if tag == "close":
            payload = item[1]
            assert isinstance(payload, tuple)
            code, _reason = payload
            close_seen = (code, _reason)
            return {"type": "websocket.disconnect", "code": code}
        if tag == "text":
            text_payload = item[1]
            assert isinstance(text_payload, str)
            return {"type": "websocket.receive", "text": text_payload}
        if tag == "bytes":
            bytes_payload = item[1]
            assert isinstance(bytes_payload, (bytes, bytearray))
            return {"type": "websocket.receive", "bytes": bytes(bytes_payload)}
        raise RuntimeError(f"runner ws-channel {channel.ch_id!r}: unknown tag {tag!r}")

    async def send(event: Message) -> None:
        ev_type = event.get("type")
        if ev_type == "websocket.accept":
            channel.accepted = True
            return
        if ev_type == "websocket.send":
            text = event.get("text")
            data = event.get("bytes")
            if text is not None:
                await channel.send_text(
                    encode_frame(WSFrame(ch_id=channel.ch_id, data=text, encoding="utf-8"))
                )
            elif data is not None:
                await channel.send_text(
                    encode_frame(
                        WSFrame(
                            ch_id=channel.ch_id,
                            data=base64.b64encode(bytes(data)).decode("ascii"),
                            encoding="base64",
                        )
                    )
                )
            return
        if ev_type == "websocket.close":
            code = event.get("code", 1000)
            reason = event.get("reason", "") or ""
            await channel.send_text(
                encode_frame(WSCloseFrame(ch_id=channel.ch_id, code=code, reason=reason))
            )
            return

    try:
        await app(scope, receive, send)
    except asyncio.CancelledError:
        # Tunnel teardown: try to inform the peer once, then re-raise.
        with contextlib.suppress(Exception):
            await channel.send_text(
                encode_frame(
                    WSCloseFrame(ch_id=channel.ch_id, code=1001, reason="runner shutdown")
                )
            )
        raise
    except Exception as exc:  # noqa: BLE001 -- log + surface as close
        _logger.warning(
            "runner ws-attach dispatch %s failed: %r",
            channel.ch_id,
            exc,
            extra={"session_id": runner_primary_session_id()},
        )
        with contextlib.suppress(Exception):
            await channel.send_text(
                encode_frame(
                    WSCloseFrame(
                        ch_id=channel.ch_id,
                        code=1011,
                        reason="runner dispatch failed",
                    )
                )
            )


async def _cancel_ws_channels(ws_channels: dict[str, _RunnerWSChannel]) -> None:
    """Cancel every in-flight WS-channel dispatch task."""
    tasks = [ch.task for ch in ws_channels.values() if ch.task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _forget_ws_channel(
    ws_channels: dict[str, _RunnerWSChannel],
    ch_id: str,
) -> Callable[[asyncio.Task[None]], None]:
    """Drop a completed WS-channel dispatch task from the table."""

    def _callback(task: asyncio.Task[None]) -> None:
        ws_channels.pop(ch_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _logger.warning(
                "runner ws-attach dispatch %s failed: %r",
                ch_id,
                exc,
                extra={"session_id": runner_primary_session_id()},
            )

    return _callback


@dataclass
class PendingRequestBody:
    """A request whose body is still arriving as chunks.

    :param frame: The request frame, which announced ``body_length`` bytes.
    :param data: The body bytes received so far.
    """

    frame: RequestFrame
    data: bytearray = field(default_factory=bytearray)


def _start_dispatch(
    app: _ASGIApp,
    frame: RequestFrame,
    send_text: Callable[[str], Awaitable[None]],
    dispatch_tasks: dict[str, asyncio.Task[None]],
    body: bytes | None = None,
    *,
    raw_body: bytes | None = None,
    is_tunnel_open: Callable[[], bool] | None = None,
) -> asyncio.Task[None]:
    """Dispatch a request frame on its own task, tracked until it completes.

    :param app: Runner ASGI application.
    :param frame: The request frame.
    :param send_text: Async WebSocket text sender.
    :param dispatch_tasks: Mutable request-id-to-task map.
    :param body: A body reassembled from chunks, if the frame didn't carry it.
    :param raw_body: Raw envelope bytes of a binary request, bypassing JSON body decoding.
    :param is_tunnel_open: Optional live socket-state check for cancellation acknowledgements.
    :returns: The dispatch task.
    """
    # Pass ``body`` only for a chunked request, so an ordinary frame keeps the
    # three-argument call that existing wrappers of ``dispatch_via_asgi`` expect.
    coro = (
        dispatch_via_asgi(app, frame, send_text, raw_body=raw_body, is_tunnel_open=is_tunnel_open)
        if body is None
        else dispatch_via_asgi(app, frame, send_text, body=body)
    )
    task = asyncio.create_task(coro, name=f"ws-tunnel-dispatch:{frame.id}")
    dispatch_tasks[frame.id] = task
    task.add_done_callback(_forget_dispatch_task(dispatch_tasks, frame.id))
    return task


async def _expect_body_chunks(
    app: _ASGIApp,
    frame: RequestFrame,
    send_text: Callable[[str], Awaitable[None]],
    dispatch_tasks: dict[str, asyncio.Task[None]],
    pending_bodies: dict[str, PendingRequestBody] | None,
) -> None:
    """Hold a request frame until the body chunks it announced arrive.

    :param app: Runner ASGI application.
    :param frame: A request frame with ``encoding="chunks"``.
    :param send_text: Async WebSocket text sender.
    :param dispatch_tasks: Mutable request-id-to-task map.
    :param pending_bodies: Connection-owned requests waiting for chunks.
    """
    if pending_bodies is None or frame.body_length is None:
        await _send_invalid_body_response(send_text, frame.id, "chunked request body not accepted")
        return
    if frame.body_length == 0:
        _start_dispatch(app, frame, send_text, dispatch_tasks, body=b"")
        return
    pending_bodies[frame.id] = PendingRequestBody(frame)


async def _receive_body_chunk(
    app: _ASGIApp,
    chunk: BodyChunk,
    send_text: Callable[[str], Awaitable[None]],
    dispatch_tasks: dict[str, asyncio.Task[None]],
    pending_bodies: dict[str, PendingRequestBody],
) -> None:
    """Add a body chunk to its request, and dispatch the request once it is whole.

    :param app: Runner ASGI application.
    :param chunk: The decoded chunk.
    :param send_text: Async WebSocket text sender.
    :param dispatch_tasks: Mutable request-id-to-task map.
    :param pending_bodies: Connection-owned requests waiting for chunks.
    """
    pending = pending_bodies.get(chunk.request_id)
    if pending is None:
        # Its request was cancelled, or the frame announcing it never came.
        _logger.debug(
            "runner: dropping a body chunk for unknown request %r",
            chunk.request_id,
            extra={"session_id": runner_primary_session_id()},
        )
        return
    pending.data += chunk.data
    expected = pending.frame.body_length or 0
    received = len(pending.data)
    if received > expected or (chunk.last and received != expected):
        del pending_bodies[chunk.request_id]
        await _send_invalid_body_response(
            send_text,
            chunk.request_id,
            f"request body length mismatch: announced {expected} bytes, received {received}",
        )
        return
    if chunk.last:
        del pending_bodies[chunk.request_id]
        _start_dispatch(app, pending.frame, send_text, dispatch_tasks, body=bytes(pending.data))


async def _send_invalid_body_response(
    send_text: Callable[[str], Awaitable[None]], request_id: str, message: str
) -> None:
    """Answer a request whose body didn't arrive as announced with a 400.

    :param send_text: Async WebSocket text sender.
    :param request_id: Tunnel request id.
    :param message: The reason.
    """
    body = json.dumps({"error": {"code": "invalid_input", "message": message}})
    await send_text(
        encode_frame(
            ResponseHeadFrame(
                id=request_id, status=400, headers=[["content-type", "application/json"]]
            )
        )
    )
    await send_text(encode_frame(ResponseBodyFrame(id=request_id, body=body, encoding="utf-8")))
    await send_text(encode_frame(ResponseEndFrame(id=request_id)))


def _cancel_request_dispatch(task: asyncio.Task[None]) -> None:
    """Cancel once, after the dispatch has had its first event-loop turn."""
    if not task.done() and not task.cancelling():
        task.cancel()


def _forget_dispatch_task(
    dispatch_tasks: dict[str, asyncio.Task[None]],
    req_id: str,
) -> Callable[[asyncio.Task[None]], None]:
    """Build a callback that forgets a completed dispatch task.

    :param dispatch_tasks: Mutable request-id-to-task map.
    :param req_id: Request id to remove, e.g.
        ``"7a0f7f7cb90f4a5fb5a8071fd0b77568"``.
    :returns: Callback suitable for
        :meth:`asyncio.Task.add_done_callback`.
    """

    def _callback(task: asyncio.Task[None]) -> None:
        """Forget the completed task and log unexpected failures.

        :param task: Completed dispatch task.
        :returns: None.
        """
        dispatch_tasks.pop(req_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _logger.warning(
                "runner tunnel dispatch %s failed: %s",
                req_id,
                exc,
                extra={"session_id": runner_primary_session_id()},
            )

    return _callback


def _tunnel_url(server_url: str, runner_id: str) -> str:
    """Build the WebSocket tunnel URL for a server and runner.

    :param server_url: HTTP(S) server base URL, e.g.
        ``"http://127.0.0.1:6767"``.
    :param runner_id: Stable runner id, e.g.
        ``"runner_0123456789abcdef"``.
    :returns: WebSocket URL for the tunnel endpoint.
    :raises ValueError: If *server_url* is not HTTP(S).
    """
    parsed = urlsplit(server_url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"server_url must use http or https, got {parsed.scheme!r}")
    scheme = "wss" if parsed.scheme == "https" else "ws"
    base_path = parsed.path.rstrip("/")
    path = f"{base_path}/v1/runners/{quote(runner_id, safe='')}/tunnel"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def _websocket_close_code(exc: WebSocketException) -> int | None:
    """Return the RECEIVED close code from a websockets exception, if any.

    Reads ``rcvd`` — the close frame the peer actually sent — rather than
    the deprecated ``ConnectionClosed.code`` shim, which can report an
    unrelated locally-sent code instead of what the server told us.

    :param exc: Exception raised by the ``websockets`` package.
    :returns: Close code such as ``4002``, or ``None`` when the
        exception does not carry one.
    """
    rcvd = getattr(exc, "rcvd", None)
    code = getattr(rcvd, "code", None)
    if isinstance(code, int):
        return code
    if isinstance(exc, ConnectionClosed):
        return None
    direct = getattr(exc, "code", None)
    if isinstance(direct, int):
        return direct
    return None


def _frame_code(close: object) -> int | None:
    """Return the code of a websockets ``Close`` frame object, if any."""
    code = getattr(close, "code", None)
    return code if isinstance(code, int) else None


@dataclass(frozen=True)
class _CloseDetails:
    """Close-frame facts for one ended connection.

    A 1006 carries no frame in either direction: the transport died without
    a close handshake, which is itself the signal an intermediary cut it.

    :param code: The connection's close code.
    :param reason: The connection's close reason.
    :param rcvd_code: Code of the close frame the peer sent, if any.
    :param sent_code: Code of the close frame this side sent, if any.
    :param scheduled_renewal: Whether this side closed it for a planned renewal.
    """

    code: int | None = None
    reason: str | None = None
    rcvd_code: int | None = None
    sent_code: int | None = None
    scheduled_renewal: bool = False

    @classmethod
    def from_error(cls, exc: BaseException) -> _CloseDetails:
        """Details carried by the exception that ended the connection."""
        return cls(
            code=websocket_close_code(exc),
            reason=websocket_close_reason(exc),
            rcvd_code=_frame_code(getattr(exc, "rcvd", None)),
            sent_code=_frame_code(getattr(exc, "sent", None)),
        )

    @classmethod
    def from_connection(cls, ws: object) -> _CloseDetails:
        """Details a connection retains after a clean close.

        ``websockets`` keeps the frames on the protocol object (asyncio
        client) or on the connection itself (legacy client).
        """
        protocol = getattr(ws, "protocol", ws)
        code = getattr(ws, "close_code", None)
        reason = getattr(ws, "close_reason", None)
        return cls(
            code=code if isinstance(code, int) else None,
            reason=reason if isinstance(reason, str) and reason else None,
            rcvd_code=_frame_code(getattr(protocol, "close_rcvd", None)),
            sent_code=_frame_code(getattr(protocol, "close_sent", None)),
        )


def _round_seconds(value: float | None) -> float | None:
    """Round a duration for a debug-log attribute; ``None`` passes through."""
    return None if value is None else round(value, 3)
