"""Loopback HTTPS + HTTP/2 listener served alongside uvicorn.

uvicorn speaks only HTTP/1.1, so a browser opens at most six connections to
it and each live SSE stream holds one. This listener serves the same ASGI app
over TLS with ALPN ``h2`` through Hypercorn, in the same event loop and
process, so every stream shares one multiplexed connection. The plain uvicorn
port keeps serving runners, hosts, and the CLI unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from omnigent.util.tunnel_limits import (
    RUNNER_TUNNEL_MAX_MESSAGE_BYTES,
    TUNNEL_KEEPALIVE_PING_INTERVAL_S,
)

if TYPE_CHECKING:
    from hypercorn.typing import ASGIFramework

logger = logging.getLogger(__name__)

ASGIApp = Any


class _LifespanBridge:
    """Answer Hypercorn's lifespan with the state uvicorn's lifespan produced.

    uvicorn already ran the app's startup; running it a second time would start
    duplicate background workers. Requests on this listener still see the same
    lifespan state through ``scope["state"]``.
    """

    def __init__(self, app: ASGIApp, lifespan_state: Mapping[str, Any]) -> None:
        self._app = app
        self._lifespan_state = lifespan_state

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "lifespan":
            await self._app(scope, receive, send)
            return
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                scope.setdefault("state", {}).update(self._lifespan_state)
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return


class HttpsListener:
    """A pre-bound Hypercorn TLS listener for one ASGI app.

    The socket is bound and the certificate loaded in the constructor, so a
    taken port or unreadable key fails before the server reports itself up.

    :param app: The ASGI app uvicorn serves.
    :param host: Loopback bind address, e.g. ``"127.0.0.1"``.
    :param port: TCP port, e.g. ``6768``; ``0`` picks a free one.
    :param certfile: PEM server certificate path.
    :param keyfile: PEM private key path.
    :param graceful_timeout: Seconds to wait for open requests on shutdown.
    :raises OSError: If the port cannot be bound.
    :raises ssl.SSLError: If the certificate or key cannot be loaded.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        host: str,
        port: int,
        certfile: Path,
        keyfile: Path,
        graceful_timeout: float,
    ) -> None:
        from hypercorn.config import Config, Sockets

        config = Config()
        config.certfile = str(certfile)
        config.keyfile = str(keyfile)
        config.alpn_protocols = ["h2", "http/1.1"]
        config.accesslog = None
        config.errorlog = logger
        config.graceful_timeout = graceful_timeout
        config.websocket_max_message_size = RUNNER_TUNNEL_MAX_MESSAGE_BYTES
        config.websocket_ping_interval = TUNNEL_KEEPALIVE_PING_INTERVAL_S
        config.create_ssl_context()
        self._app = app
        self._config = config
        self._graceful_timeout = graceful_timeout
        # Listen now: a bound-but-not-listening socket would let a second
        # SO_REUSEADDR bind to the same port succeed and fail only later.
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        listening = socket.create_server((host, port), family=family, backlog=config.backlog)
        listening.setblocking(False)
        self._sockets = Sockets(secure_sockets=[listening], insecure_sockets=[], quic_sockets=[])
        self._stop = asyncio.Event()
        self.port: int = listening.getsockname()[1]

    async def serve(self, lifespan_state: Mapping[str, Any]) -> None:
        """Serve until :meth:`request_stop`, sharing uvicorn's lifespan state.

        :param lifespan_state: ``uvicorn.Server.lifespan.state`` after startup.
        """
        from hypercorn.asyncio.run import worker_serve
        from hypercorn.utils import wrap_app

        # The bridge is a plain ASGI callable; Hypercorn types scopes as TypedDicts.
        bridge = cast("ASGIFramework", _LifespanBridge(self._app, lifespan_state))
        app = wrap_app(bridge, self._config.wsgi_max_body_size, "asgi")
        try:
            await worker_serve(
                app, self._config, sockets=self._sockets, shutdown_trigger=self._stop.wait
            )
        finally:
            self.close()

    def request_stop(self) -> None:
        """Stop accepting connections and let open requests finish."""
        self._stop.set()

    async def wait_stopped(self, task: asyncio.Task[None]) -> None:
        """Await *task* (running :meth:`serve`) within the graceful window.

        Connections that outlive the window are cancelled with the task. A
        cancellation of the caller cancels the task and propagates.
        """
        try:
            await asyncio.wait_for(asyncio.shield(task), self._graceful_timeout + 1)
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            task.cancel()
            if _current_task_is_cancelling():
                raise
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                if _current_task_is_cancelling():
                    raise

    def close(self) -> None:
        """Release the bound socket; safe to call more than once."""
        for sock in self._sockets.secure_sockets:
            with contextlib.suppress(OSError):
                sock.close()


def _current_task_is_cancelling() -> bool:
    """Whether the running task itself was cancelled, not just an awaited task."""
    current = asyncio.current_task()
    return current is not None and current.cancelling() > 0
