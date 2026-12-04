"""WebSocket endpoint forwarding a sandbox loopback port to the desktop.

``WS /sessions/{session_id}/resources/ports/{port}/connect`` relays
raw bytes between the caller and a dev server listening on
``127.0.0.1:{port}`` on the session runner's host, through the
runner's existing outbound tunnel — the same multiplexed
``ws.open`` / ``ws.frame`` / ``ws.close`` channel the terminal
attach uses. The runner route dials loopback only; this route
decides who may ask for it.

Security properties, mirroring the issue's requirements:

- Caller: the session owner, or a person with a direct EDIT or
  MANAGE grant on the session (or its parent). No admin bypass,
  no public grant. Access is re-checked while a forward is open
  and the forward closes on revoke.
- Runner-minted tokens are refused: a managed runner holds an
  owner token, so the agent must not open forwards by itself.
- Bearer only, and browser ``Origin`` headers are rejected: the
  relay is for the desktop's main process, not for web pages.
- Limits: per-user and per-runner caps on open forwards, plus an
  idle timeout. Audit log events on open and close.
- Forwarded traffic never appears in the transcript.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Callable
from typing import Any, Final

import httpx
from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from fastapi.responses import JSONResponse
from starlette import status

from omnigent.debug_logging import debug_event, set_current_user_id
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.port_forward import list_loopback_listening_ports, validate_loopback_port
from omnigent.runtime import get_runner_router, get_runner_ws_factory
from omnigent.server._runner_ws_tunnel import (
    RunnerRuntimeSupportWSError,
    RunnerUnavailableWSError,
    WrongReplicaWSError,
)
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.ws_origin import FORBIDDEN_ORIGIN_CLOSE_CODE
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.terminals.ws_common import WS_CLOSE_INTERNAL_ERROR, WS_CLOSE_WRONG_REPLICA

_logger = logging.getLogger(__name__)

_WS_CLOSE_INTERNAL_ERROR: Final[int] = WS_CLOSE_INTERNAL_ERROR
_WS_CLOSE_WRONG_REPLICA: Final[int] = WS_CLOSE_WRONG_REPLICA
_WS_CLOSE_TRY_AGAIN_LATER: Final[int] = 1013
# Poll interval while an await_launch forward waits for a waking runner.
_RUNNER_WS_RETRY_S: Final[float] = 0.1


def _env_int(name: str, default: int) -> int:
    """Read an integer limit from the environment, falling back on bad input."""
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


class PortForwardLimiter:
    """In-memory caps on concurrently open port forwards.

    Counts are per user and per runner. A forward holds one slot
    in each count until it closes, so one user cannot starve the
    deployment and one runner cannot be buried in forwards.
    """

    def __init__(self, *, max_per_user: int, max_per_runner: int) -> None:
        self._max_per_user = max_per_user
        self._max_per_runner = max_per_runner
        self._per_user: dict[str, int] = {}
        self._per_runner: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, user_id: str, runner_id: str) -> bool:
        """Take one slot for (*user_id*, *runner_id*), or refuse."""
        async with self._lock:
            if self._per_user.get(user_id, 0) >= self._max_per_user:
                return False
            if self._per_runner.get(runner_id, 0) >= self._max_per_runner:
                return False
            self._per_user[user_id] = self._per_user.get(user_id, 0) + 1
            self._per_runner[runner_id] = self._per_runner.get(runner_id, 0) + 1
            return True

    async def release(self, user_id: str, runner_id: str) -> None:
        """Return one slot taken by :meth:`acquire`."""
        async with self._lock:
            if self._per_user.get(user_id, 0) > 0:
                self._per_user[user_id] -= 1
            if self._per_runner.get(runner_id, 0) > 0:
                self._per_runner[runner_id] -= 1


def create_port_forward_router(
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    conversation_store: ConversationStore | None = None,
    max_per_user: int | None = None,
    max_per_runner: int | None = None,
    idle_timeout_s: float | None = None,
    recheck_s: float | None = None,
) -> APIRouter:
    """
    Build the router exposing the port-forward relay WebSocket route.

    Wired into the FastAPI app under the ``/v1`` prefix in
    :func:`omnigent.server.app.create_app`, next to the terminal
    attach router it mirrors.

    :param auth_provider: Optional provider used to authenticate
        the WebSocket handshake. When ``None`` and permissions are
        disabled, forwarding behaves as before for single-user /
        local deployments.
    :param permission_store: Optional session permission store.
        When provided, only the owner or a direct EDIT / MANAGE
        grantee may forward a port.
    :param conversation_store: Conversation store used by the
        permission checks and sub-agent parent resolution.
    :param max_per_user: Cap on open forwards per user; defaults
        to ``OMNIGENT_PORT_FORWARD_MAX_PER_USER`` (8).
    :param max_per_runner: Cap on open forwards per runner;
        defaults to ``OMNIGENT_PORT_FORWARD_MAX_PER_RUNNER`` (16).
    :param idle_timeout_s: Close a forward after this many seconds
        with no traffic in either direction; defaults to
        ``OMNIGENT_PORT_FORWARD_IDLE_TIMEOUT_S`` (1800).
    :param recheck_s: How often to re-check the caller's grant
        while a forward is open; defaults to
        ``OMNIGENT_PORT_FORWARD_RECHECK_S`` (60).
    :returns: An :class:`APIRouter` carrying the relay route.
    """
    router = APIRouter()
    limiter = PortForwardLimiter(
        max_per_user=(
            max_per_user
            if max_per_user is not None
            else _env_int("OMNIGENT_PORT_FORWARD_MAX_PER_USER", 8)
        ),
        max_per_runner=(
            max_per_runner
            if max_per_runner is not None
            else _env_int("OMNIGENT_PORT_FORWARD_MAX_PER_RUNNER", 16)
        ),
    )
    idle_timeout = (
        idle_timeout_s
        if idle_timeout_s is not None
        else float(_env_int("OMNIGENT_PORT_FORWARD_IDLE_TIMEOUT_S", 1800))
    )
    recheck_interval = (
        recheck_s
        if recheck_s is not None
        else float(_env_int("OMNIGENT_PORT_FORWARD_RECHECK_S", 60))
    )

    @router.websocket("/sessions/{session_id}/resources/ports/{port}/connect")
    async def forward_port_by_session(
        websocket: WebSocket,
        session_id: str,
        port: int,
    ) -> None:
        user_id = await _authorize_port_forward(
            websocket,
            session_id=session_id,
            auth_provider=auth_provider,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )
        set_current_user_id(user_id)
        try:
            validate_loopback_port(port)
        except ValueError as exc:
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION,
                reason=str(exc),
            )
            return
        await websocket.accept()
        started_at = time.monotonic()
        stats = {"bytes_in": 0, "bytes_out": 0}
        runner_id = await _resolve_runner_id(session_id)
        acquired = False
        if runner_id is not None:
            acquired = await limiter.acquire(user_id or "", runner_id)
            if not acquired:
                await websocket.close(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason="port-forward limit reached",
                )
                return
        _note_runner_work(runner_id)
        _logger.info(
            "port forward opened for session %s port %s by %s",
            session_id,
            port,
            user_id,
            extra=debug_event(
                "port_forward_open",
                session_id=session_id,
                phase="opened",
                port=port,
                caller=user_id,
            ),
        )
        try:
            ws_factory = get_runner_ws_factory()
            if ws_factory is None:
                await websocket.close(
                    code=_WS_CLOSE_INTERNAL_ERROR,
                    reason="runner relay not available",
                )
                return
            runner_path = f"/v1/sessions/{session_id}/resources/ports/{port}/connect"
            try:
                runner_cm = await _wait_for_runner_ws(ws_factory, runner_path)
            except WrongReplicaWSError:
                await websocket.close(
                    code=_WS_CLOSE_WRONG_REPLICA,
                    reason="host on another replica; retry without slice key",
                )
                return
            except RunnerUnavailableWSError:
                await websocket.close(
                    code=_WS_CLOSE_TRY_AGAIN_LATER,
                    reason="session runner is not connected",
                )
                return
            except RunnerRuntimeSupportWSError as exc:
                await websocket.close(
                    code=_WS_CLOSE_INTERNAL_ERROR,
                    reason=f"{exc.code}: upgrade host/runner or restore the session agent bundle",
                )
                return
            except Exception:  # noqa: BLE001
                await websocket.close(
                    code=_WS_CLOSE_INTERNAL_ERROR,
                    reason="runner attach factory failed",
                )
                return
            try:
                async with runner_cm as runner_ws:
                    await _shuttle_port_forward(
                        websocket,
                        runner_ws,
                        stats=stats,
                        idle_timeout_s=idle_timeout,
                        recheck_interval_s=recheck_interval,
                        recheck=lambda: _has_port_forward_access(
                            user_id,
                            session_id,
                            permission_store,
                            conversation_store,
                        ),
                        on_activity=lambda: _note_runner_work(runner_id),
                    )
            except _RunnerWSClosed as closed:
                code = (
                    closed.code
                    if closed.code and closed.code >= 1000
                    else _WS_CLOSE_INTERNAL_ERROR
                )
                with contextlib.suppress(RuntimeError):
                    await websocket.close(code=code, reason=closed.reason or "")
            except Exception:  # noqa: BLE001
                with contextlib.suppress(RuntimeError):
                    await websocket.close(
                        code=_WS_CLOSE_INTERNAL_ERROR,
                        reason="port forward proxy failed",
                    )
        finally:
            if acquired and runner_id is not None:
                await limiter.release(user_id or "", runner_id)
            _logger.info(
                "port forward closed for session %s port %s by %s "
                "bytes_in=%s bytes_out=%s duration_s=%.1f",
                session_id,
                port,
                user_id,
                stats["bytes_in"],
                stats["bytes_out"],
                time.monotonic() - started_at,
                extra=debug_event(
                    "port_forward_close",
                    session_id=session_id,
                    phase="closed",
                    port=port,
                    caller=user_id,
                    bytes_in=stats["bytes_in"],
                    bytes_out=stats["bytes_out"],
                    duration_s=round(time.monotonic() - started_at, 1),
                ),
            )

    @router.get("/sessions/{session_id}/resources/ports")
    async def list_listening_ports_by_session(
        request: Request,
        session_id: str,
    ) -> JSONResponse:
        """List loopback TCP ports listening in a session's sandbox.

        Same authorization as the relay (owner or direct EDIT /
        MANAGE, Bearer only, no browser Origin, no runner-minted
        token). Proxies the runner's list over the tunnel; with no
        runner router configured (in-process / local setups) it
        lists this host's own listeners instead.
        """
        user_id, conversation = await _authorize_port_forward_http(
            request,
            session_id=session_id,
            auth_provider=auth_provider,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )
        set_current_user_id(user_id)
        runner_router = get_runner_router()
        if runner_router is None:
            return JSONResponse({"ports": list_loopback_listening_ports()})
        try:
            routed = await asyncio.to_thread(
                runner_router.client_for_session_resources,
                session_id,
                conversation=conversation,
            )
        except (OmnigentError, httpx.HTTPError) as exc:
            raise HTTPException(
                status_code=502,
                detail="session runner is not available",
            ) from exc
        try:
            resp = await routed.client.get(
                f"/v1/sessions/{session_id}/resources/ports",
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail="session runner is not available",
            ) from exc
        if resp.status_code != 200:
            _logger.warning(
                "listening ports: runner returned %d for session=%s",
                resp.status_code,
                session_id,
                extra={"session_id": session_id},
            )
            raise HTTPException(
                status_code=502,
                detail="runner listening-ports endpoint failed",
            )
        try:
            body = resp.json()
        except ValueError as exc:
            raise HTTPException(
                status_code=502,
                detail="runner listening-ports endpoint returned malformed response",
            ) from exc
        ports = _validate_listening_ports_body(body)
        if ports is None:
            _logger.warning(
                "listening ports: malformed runner response for session=%s",
                session_id,
                extra={"session_id": session_id},
            )
            raise HTTPException(
                status_code=502,
                detail="runner listening-ports endpoint returned malformed response",
            )
        return JSONResponse({"ports": ports})

    return router


async def _authorize_port_forward(
    websocket: WebSocket,
    *,
    session_id: str,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore | None,
) -> str | None:
    """Authorize a port-forward WebSocket before accepting it.

    Bearer only, no browser ``Origin``, no runner-minted token,
    and — when permissions are enabled — only the session owner
    or a direct EDIT / MANAGE grantee. Admin status and public
    grants deliberately do not qualify.
    """
    origin = websocket.headers.get("origin")
    if origin is not None and origin != OMNIGENT_INTERNAL_WS_ORIGIN:
        raise WebSocketException(
            code=FORBIDDEN_ORIGIN_CLOSE_CODE,
            reason="browser origin not allowed on the port-forward relay",
        )
    auth_header = websocket.headers.get("authorization", "")
    if not auth_header.startswith("Bearer ") or not auth_header[7:].strip():
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Bearer authentication required",
        )
    if RUNNER_TUNNEL_TOKEN_HEADER in websocket.headers:
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="runner tokens cannot open port forwards",
        )
    if auth_provider is not None and getattr(auth_provider, "is_runner_token", None) is not None:
        if auth_provider.is_runner_token(websocket):  # type: ignore[attr-defined]
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="runner-minted tokens cannot open port forwards",
            )
    if permission_store is None:
        return auth_provider.get_user_id(websocket) if auth_provider is not None else None
    if auth_provider is None or conversation_store is None:
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="port forward authorization is not configured",
        )
    user_id = auth_provider.get_user_id(websocket)
    if user_id is None:
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="authentication required",
        )
    if not await _has_port_forward_access(
        user_id, session_id, permission_store, conversation_store
    ):
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="not authorized",
        )
    return user_id


async def _authorize_port_forward_http(
    request: Request,
    *,
    session_id: str,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore | None,
) -> tuple[str | None, Conversation | None]:
    """Authorize a port-forward list call, mirroring the relay route.

    Bearer only, no browser ``Origin``, no runner-minted token,
    and — when permissions are enabled — only the session owner
    or a direct EDIT / MANAGE grantee. Admin status and public
    grants deliberately do not qualify. Raises 403 for a refused
    caller and 404 for an unknown session.

    :returns: The caller id and the loaded conversation (``None``
        when no conversation store is configured).
    """
    origin = request.headers.get("origin")
    if origin is not None and origin != OMNIGENT_INTERNAL_WS_ORIGIN:
        raise HTTPException(
            status_code=403,
            detail="browser origin not allowed on the port-forward list",
        )
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer ") or not auth_header[7:].strip():
        raise HTTPException(status_code=403, detail="Bearer authentication required")
    if RUNNER_TUNNEL_TOKEN_HEADER in request.headers:
        raise HTTPException(
            status_code=403,
            detail="runner tokens cannot list listening ports",
        )
    if auth_provider is not None and getattr(auth_provider, "is_runner_token", None) is not None:
        if auth_provider.is_runner_token(request):  # type: ignore[attr-defined]
            raise HTTPException(
                status_code=403,
                detail="runner-minted tokens cannot list listening ports",
            )
    conversation: Conversation | None = None
    if conversation_store is not None:
        conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="session not found")
    if permission_store is None:
        user_id = auth_provider.get_user_id(request) if auth_provider is not None else None
        return user_id, conversation
    if auth_provider is None or conversation_store is None:
        raise HTTPException(
            status_code=403,
            detail="port forward authorization is not configured",
        )
    user_id = auth_provider.get_user_id(request)
    if user_id is None:
        raise HTTPException(status_code=403, detail="authentication required")
    if not await _has_port_forward_access(
        user_id, session_id, permission_store, conversation_store
    ):
        raise HTTPException(status_code=403, detail="not authorized")
    return user_id, conversation


def _validate_listening_ports_body(body: object) -> list[int] | None:
    """Validate a runner ``{"ports": [...]}`` body, or return ``None``."""
    if not isinstance(body, dict):
        return None
    ports = body.get("ports")
    if not isinstance(ports, list):
        return None
    validated: list[int] = []
    for port in ports:
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            return None
        validated.append(port)
    return validated


async def _has_port_forward_access(
    user_id: str | None,
    session_id: str,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore | None,
) -> bool:
    """Whether *user_id* may forward a port on *session_id*.

    Direct EDIT / MANAGE / OWNER grant on the session or any of
    its parents (sub-agent sessions delegate to the parent).
    Admin status and the public grant are deliberately ignored.
    With permissions disabled, everyone may forward.
    """
    if permission_store is None:
        return True
    if user_id is None:
        return False

    def _check() -> bool:
        conversation_id = session_id
        for _ in range(5):
            grant = permission_store.get_direct(user_id, conversation_id)
            if grant is not None and grant.level >= LEVEL_EDIT:
                return True
            if conversation_store is None:
                return False
            conversation = conversation_store.get_conversation(conversation_id)
            if conversation is None or conversation.parent_conversation_id is None:
                return False
            conversation_id = conversation.parent_conversation_id
        return False

    return await asyncio.to_thread(_check)


async def _resolve_runner_id(session_id: str) -> str | None:
    """Resolve the runner id pinned to *session_id*, if routable."""
    router = get_runner_router()
    if router is None:
        return None
    try:
        routed = await asyncio.to_thread(router.client_for_existing_conversation, session_id)
    except Exception:  # noqa: BLE001 -- unroutable sessions simply skip caps/keep-alive
        return None
    return routed.runner_id if routed is not None else None


def _note_runner_work(runner_id: str | None) -> None:
    """Mark the runner as in use so idle-pause does not stop it mid-preview."""
    if runner_id is None:
        return
    try:
        from omnigent.server.managed_host_keepalive import record_work_dispatched

        record_work_dispatched(runner_id)
    except Exception:  # noqa: BLE001 -- keep-alive is best-effort
        pass


async def _wait_for_runner_ws(ws_factory: Callable[[str], Any], runner_path: str) -> Any:
    """Open the runner WS once its tunnel connects, for a waking runner."""
    from omnigent.entities import session_resources

    loop = asyncio.get_running_loop()
    deadline = loop.time() + session_resources.TERMINAL_LAUNCH_ATTACH_WAIT_S
    while True:
        try:
            return await asyncio.to_thread(ws_factory, runner_path)
        except RunnerUnavailableWSError:
            if loop.time() >= deadline:
                raise
            await asyncio.sleep(_RUNNER_WS_RETRY_S)


class _RunnerWSClosed(Exception):
    """Carries a runner-side close so the browser side mirrors it."""

    def __init__(self, code: int | None, reason: str | None) -> None:
        super().__init__(f"runner WS closed: code={code} reason={reason!r}")
        self.code = code
        self.reason = reason


async def _shuttle_port_forward(
    browser_ws: WebSocket,
    runner_ws: object,
    *,
    stats: dict[str, int],
    idle_timeout_s: float,
    recheck_interval_s: float,
    recheck: Callable[[], Any],
    on_activity: Callable[[], None] | None = None,
) -> None:
    """Pump raw bytes between the desktop and the runner, with guards.

    Binary frames in both directions; text frames are ignored.
    The shuttle ends when either side closes, when no traffic
    flows for *idle_timeout_s*, or when the periodic permission
    re-check fails (the grant was revoked mid-forward).
    """
    from websockets.exceptions import ConnectionClosed

    last_activity = time.monotonic()
    stopped = asyncio.Event()

    def _touch() -> None:
        nonlocal last_activity
        last_activity = time.monotonic()
        if on_activity is not None:
            on_activity()

    async def _client_to_runner() -> None:
        try:
            while not stopped.is_set():
                msg = await browser_ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    return
                data = msg.get("bytes")
                if data is None:
                    continue
                stats["bytes_in"] += len(data)
                _touch()
                await runner_ws.send(data)  # type: ignore[attr-defined]
        except WebSocketDisconnect:
            return
        except ConnectionClosed:
            return

    async def _runner_to_client() -> None:
        try:
            while not stopped.is_set():
                msg = await runner_ws.recv()  # type: ignore[attr-defined]
                if isinstance(msg, bytes | bytearray | memoryview):
                    data = bytes(msg)
                    stats["bytes_out"] += len(data)
                    _touch()
                    await browser_ws.send_bytes(data)
                # Text frames carry no port-forward traffic; ignore them.
        except ConnectionClosed as cc:
            rcvd = cc.rcvd
            code = rcvd.code if rcvd is not None else None
            reason = rcvd.reason if rcvd is not None else None
            raise _RunnerWSClosed(code, reason) from cc

    async def _watchdog() -> None:
        try:
            while not stopped.is_set():
                await asyncio.sleep(min(recheck_interval_s, idle_timeout_s))
                if time.monotonic() - last_activity >= idle_timeout_s:
                    return
                if not await recheck():
                    return
        except asyncio.CancelledError:
            return

    client_task = asyncio.create_task(_client_to_runner())
    runner_task = asyncio.create_task(_runner_to_client())
    watchdog_task = asyncio.create_task(_watchdog())
    try:
        done, _pending = await asyncio.wait(
            {client_task, runner_task, watchdog_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            exc = task.exception()
            if isinstance(exc, _RunnerWSClosed):
                raise exc
            if exc is not None:
                _logger.warning("port-forward proxy: task crashed: %r", exc)
    finally:
        stopped.set()
        for task in (client_task, runner_task, watchdog_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
