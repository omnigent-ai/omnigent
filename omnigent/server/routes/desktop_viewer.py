"""WebSocket routes for the host desktop viewer.

``/hosts/{host_id}/desktop/attach`` is the browser's socket; the server then asks
the host, over its control tunnel, to dial ``/hosts/{host_id}/desktop/data`` with
a single-use ticket, and splices the two. See ``designs/DESKTOP_VIEWER.md``.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, WebSocket

from omnigent.db.db_models import InvalidUuidError, uuid_to_bytes
from omnigent.host.frames import DESKTOP_TICKET_HEADER
from omnigent.server.auth import AuthProvider
from omnigent.server.desktop_viewer import (
    WS_CLOSE_DESKTOP_FORBIDDEN,
    WS_CLOSE_DESKTOP_NOT_FOUND,
    WS_CLOSE_DESKTOP_RETRY,
    DesktopTicketStore,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.host_tunnel import authenticate_host_peer
from omnigent.stores.host_store import HostStore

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
