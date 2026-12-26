"""WebSocket routes for the host desktop viewer.

``/hosts/{host_id}/desktop/attach`` is the browser's socket; the server then asks
the host, over its control tunnel, to dial ``/hosts/{host_id}/desktop/data`` with
a single-use ticket, and splices the two. See ``designs/DESKTOP_VIEWER.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from fastapi import APIRouter, WebSocket

from omnigent.db.db_models import InvalidUuidError, uuid_to_bytes
from omnigent.host.frames import (
    CAP_DESKTOP_VNC,
    DESKTOP_TICKET_HEADER,
    HostDesktopOpenFrame,
    encode_host_frame,
)
from omnigent.server import desktop_viewer, server_config
from omnigent.server.auth import AuthProvider, local_single_user_enabled, reauthenticate_user_id
from omnigent.server.desktop_viewer import (
    WS_CLOSE_DESKTOP_BUSY,
    WS_CLOSE_DESKTOP_FORBIDDEN,
    WS_CLOSE_DESKTOP_HOST_OFFLINE,
    WS_CLOSE_DESKTOP_NOT_FOUND,
    WS_CLOSE_DESKTOP_RETRY,
    WS_CLOSE_DESKTOP_UNSUPPORTED,
    DesktopByteBuffer,
    DesktopTicketStore,
    PendingDesktopAttach,
    pump_receive,
    splice_desktop_streams,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._host_launch import _deployment_is_sharded
from omnigent.server.routes.host_tunnel import authenticate_host_peer
from omnigent.server.ws_origin import origin_trusted_for_host_request, parse_allowed_origins
from omnigent.stores.host_store import HostStore, host_is_live
from omnigent.terminals.ws_common import WS_CLOSE_WRONG_REPLICA

_logger = logging.getLogger(__name__)


def desktop_viewer_enabled(ws: WebSocket) -> bool:
    """Read ``desktop_viewer`` live; a failing flag provider reads as off."""
    flags = getattr(ws.app.state, "feature_flags", None)
    try:
        return flags is not None and flags.enabled(Feature.DESKTOP_VIEWER)
    except Exception:
        _logger.warning("Couldn't read desktop_viewer; treating it as off", exc_info=True)
        return False


def _canonical_host_id(host_id: str) -> str | None:
    try:
        return uuid_to_bytes(host_id).hex()
    except InvalidUuidError:
        return None


def _origin_trusted(ws: WebSocket) -> bool:
    # The global WS policy passes any Origin in authenticated mode, so check it here.
    return origin_trusted_for_host_request(
        ws.headers.get("origin"),
        request_hosts=[ws.headers.get("host", ""), ws.headers.get("x-forwarded-host", "")],
        local_mode=local_single_user_enabled(),
        extra_allowed=parse_allowed_origins(),
    )


async def _close(ws: WebSocket, code: int, reason: str) -> None:
    with contextlib.suppress(RuntimeError):
        await ws.close(code=code, reason=reason)


async def _wait_for_data_socket(
    pending: PendingDesktopAttach, browser_reader: asyncio.Task[tuple[int, str]]
) -> WebSocket | None:
    ready = asyncio.create_task(pending.data_ready.wait())
    try:
        await asyncio.wait(
            {ready, browser_reader},
            timeout=max(0.0, pending.expires_at - time.monotonic()),
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        ready.cancel()
    return pending.data_socket


def create_desktop_viewer_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    *,
    auth_provider: AuthProvider | None = None,
    ticket_store: DesktopTicketStore | None = None,
) -> APIRouter:
    """
    Build the desktop viewer's attach and data WebSocket routes.

    :param host_registry: Live host connections on this replica.
    :param host_store: Persistent host rows, for ownership.
    :param auth_provider: Authenticates both sockets; ``None`` is single-user local.
    :param ticket_store: This replica's tickets; a fresh store when omitted.
    :returns: Router mounted with ``prefix="/v1"``.
    """
    router = APIRouter()
    tickets = ticket_store or DesktopTicketStore()

    async def still_allowed(
        ws: WebSocket, host_id: str, connection: HostConnection, viewer: str | None
    ) -> tuple[int, str] | None:
        if not desktop_viewer_enabled(ws):
            return WS_CLOSE_DESKTOP_NOT_FOUND, "desktop viewer turned off"
        if host_registry.get(host_id) is not connection:
            return WS_CLOSE_DESKTOP_RETRY, "host reconnected"
        if viewer is None or auth_provider is None:
            return None
        host = await asyncio.to_thread(host_store.get_host, host_id)
        signed_in = await asyncio.to_thread(reauthenticate_user_id, auth_provider, ws)
        if host is None or host.user_id != viewer or signed_in != viewer:
            return WS_CLOSE_DESKTOP_FORBIDDEN, "no longer allowed to see this desktop"
        return None

    @router.websocket("/hosts/{host_id}/desktop/attach")
    async def desktop_attach(ws: WebSocket, host_id: str) -> None:
        """Relay a host owner's browser to the host's VNC desktop."""
        # Every refusal before accept() happens before any I/O to the host.
        if not desktop_viewer_enabled(ws):
            await ws.close(code=WS_CLOSE_DESKTOP_NOT_FOUND, reason="not found")
            return
        canonical = _canonical_host_id(host_id)
        viewer = auth_provider.get_user_id(ws) if auth_provider is not None else None
        if auth_provider is not None and viewer is None:
            await ws.close(code=1008, reason="authentication required")
            return
        host = (
            None if canonical is None else await asyncio.to_thread(host_store.get_host, canonical)
        )
        if host is None:
            await ws.close(code=WS_CLOSE_DESKTOP_NOT_FOUND, reason="not found")
            return
        # Host owner only, like host directory listing: the desktop shows every session.
        if viewer is not None and host.user_id != viewer:
            await ws.close(code=WS_CLOSE_DESKTOP_FORBIDDEN, reason="not your host")
            return
        if not _origin_trusted(ws):
            await ws.close(code=WS_CLOSE_DESKTOP_FORBIDDEN, reason="untrusted origin")
            return
        await ws.accept()
        connection = host_registry.get(host.host_id)
        if connection is None:
            if _deployment_is_sharded() and host_is_live(host):
                await _close(ws, WS_CLOSE_WRONG_REPLICA, "host is on another replica")
            else:
                await _close(ws, WS_CLOSE_DESKTOP_HOST_OFFLINE, "host is offline")
            return
        if CAP_DESKTOP_VNC not in connection.hello.capabilities:
            await _close(ws, WS_CLOSE_DESKTOP_UNSUPPORTED, "host has no desktop to show")
            return
        max_live = server_config.desktop_viewer_max_viewers()
        if not tickets.admit(
            host.host_id,
            max_pending=server_config.desktop_viewer_max_pending_attaches(),
            max_live=max_live,
        ):
            await _close(ws, WS_CLOSE_DESKTOP_BUSY, "too many desktop viewers")
            return
        ticket, pending = tickets.mint(
            host_id=host.host_id, connection=connection, owner=connection.owner
        )
        buffer_bytes = server_config.desktop_viewer_buffer_bytes()
        browser_to_host = DesktopByteBuffer(buffer_bytes)
        browser_reader = asyncio.create_task(pump_receive(ws, browser_to_host))
        try:
            try:
                host_registry.send_text(
                    connection,
                    encode_host_frame(HostDesktopOpenFrame(pending.attach_id, ticket)),
                )
            except ConnectionError:
                await _close(ws, WS_CLOSE_DESKTOP_RETRY, "host reconnected")
                return
            data = await _wait_for_data_socket(pending, browser_reader)
            tickets.abandon(pending)
            if browser_reader.done():
                return
            if data is None:
                await _close(ws, WS_CLOSE_DESKTOP_RETRY, "desktop setup did not complete")
                return
            if not tickets.go_live(pending, max_live=max_live):
                await _close(data, WS_CLOSE_DESKTOP_BUSY, "too many desktop viewers")
                await _close(ws, WS_CLOSE_DESKTOP_BUSY, "too many desktop viewers")
                return
            try:
                await splice_desktop_streams(
                    ws,
                    data,
                    browser_reader=browser_reader,
                    browser_to_host=browser_to_host,
                    buffer_bytes=buffer_bytes,
                    still_allowed=lambda: still_allowed(ws, host.host_id, connection, viewer),
                    recheck_interval_s=desktop_viewer.RECHECK_INTERVAL_S,
                )
            finally:
                tickets.end_live(pending)
        finally:
            tickets.abandon(pending)
            browser_reader.cancel()
            with contextlib.suppress(BaseException):
                await browser_reader
            pending.finished.set()

    @router.websocket("/hosts/{host_id}/desktop/data")
    async def desktop_data(ws: WebSocket, host_id: str) -> None:
        """Accept a host's data socket for the attach its ticket names."""
        if not desktop_viewer_enabled(ws):
            await ws.close(code=WS_CLOSE_DESKTOP_NOT_FOUND, reason="not found")
            return
        canonical = _canonical_host_id(host_id)
        if canonical is None:
            await ws.close(code=WS_CLOSE_DESKTOP_NOT_FOUND, reason="not found")
            return
        peer = await authenticate_host_peer(ws, canonical, host_store, auth_provider)
        if peer is None:
            await ws.close(code=4004, reason="unauthenticated")
            return
        pending = tickets.consume(
            ws.headers.get(DESKTOP_TICKET_HEADER, ""),
            host_id=canonical,
            connection=host_registry.get(canonical),
            owner=peer.owner,
        )
        if pending is None:
            await ws.close(code=WS_CLOSE_DESKTOP_FORBIDDEN, reason="invalid desktop ticket")
            return
        await ws.accept()
        if not pending.deliver(ws):
            await ws.close(code=WS_CLOSE_DESKTOP_RETRY, reason="desktop attach ended")
            return
        # The attach route owns this socket now; hold the handler open until it's done.
        await pending.finished.wait()

    return router
