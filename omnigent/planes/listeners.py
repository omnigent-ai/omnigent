"""Serve each supervised plane on its own listeners."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import uvicorn
from uvicorn.main import STARTUP_FAILURE

from omnigent.planes.api import PLANE_TOKEN_HEADER
from omnigent.planes.handlers import (
    SharedTokenAuth,
    create_session_plane_app,
    create_ticket_write_plane_app,
)
from omnigent.planes.http_client import (
    HttpTicketWrites,
    HttpTurnDelivery,
    LazyHttpTicketActivity,
)
from omnigent.planes.supervisor import ChildTransport
from omnigent.server.graceful_shutdown import ShutdownSignalingServer


@contextmanager
def unix_listener(path: str) -> Iterator[socket.socket]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(path)
        os.chmod(path, 0o600)
        listener.listen(128)
        listener.setblocking(False)
        yield listener


class _Server(ShutdownSignalingServer):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # One loop owns signals for both listeners, and stops them together.
        yield


def install_forwarding(app: Any, plane: str, transport: ChildTransport) -> None:
    """Wire the private project route boundary or the session-side forwarder."""
    from omnigent.planes.forwarding import ProjectForwarder, ProjectRoutesOnly

    base_path = app.state.base_path
    if plane == "project":
        app.add_middleware(
            ProjectRoutesOnly,
            routes=tuple(app.routes),
            auth=SharedTokenAuth(transport.token),
            base_path=base_path,
            internal_app=create_ticket_write_plane_app(app, auth=SharedTokenAuth(transport.token)),
        )
    else:
        app.add_middleware(
            ProjectForwarder,
            routes=app.state.project_served_routes,
            socket_path=transport.project_socket,
            token=transport.token,
            base_path=base_path,
        )


def wire_ticket_activity_peer(app: Any, transport: ChildTransport) -> LazyHttpTicketActivity:
    """Send the project plane's ticket hints to the session plane's internal socket.

    The caller closes the returned peer off the event loop.
    """

    def build_client() -> httpx.Client:
        # Built on the first send, off the event loop; httpx loads its CA bundle here.
        return httpx.Client(
            base_url="http://session-plane",
            headers={PLANE_TOKEN_HEADER: transport.token},
            transport=httpx.HTTPTransport(uds=transport.internal_socket),
            trust_env=False,
        )

    peer = LazyHttpTicketActivity(build_client)
    app.state.ticket_activity_peer = peer
    return peer


async def serve(
    app: Any,
    config: uvicorn.Config,
    plane: str,
    listener: socket.socket | None,
    transport: ChildTransport,
) -> None:
    install_forwarding(app, plane, transport)
    delivery = None
    writer = None
    peer = None
    servers: list[tuple[_Server, list[socket.socket] | None]] = []
    with contextlib.ExitStack() as stack:
        if plane == "project":
            delivery = HttpTurnDelivery(
                token=transport.token,
                transport=httpx.AsyncHTTPTransport(uds=transport.internal_socket),
            )
            app.state.turn_delivery = delivery
            peer = wire_ticket_activity_peer(app, transport)
            public_socket = stack.enter_context(unix_listener(transport.project_socket))
            servers.append((_Server(config), [public_socket]))
        else:
            if app.state.factory is not None and app.state.factory.ticket_writes is None:
                writer = HttpTicketWrites(
                    token=transport.token,
                    transport=lambda: httpx.AsyncHTTPTransport(uds=transport.project_socket),
                )
                app.state.factory.ticket_writes = writer
            internal = create_session_plane_app(app, auth=SharedTokenAuth(transport.token))
            internal_socket = stack.enter_context(unix_listener(transport.internal_socket))
            private_config = uvicorn.Config(internal, lifespan="off", log_config=None)
            servers.extend(
                [
                    (_Server(config), [listener] if listener is not None else None),
                    (_Server(private_config), [internal_socket]),
                ]
            )
        loop = asyncio.get_running_loop()

        stopping = False

        def stop(signum: int) -> None:
            nonlocal stopping
            stopping = True
            for server, _ in servers:
                server.handle_exit(signum, None)

        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop, signum)
        tasks = [asyncio.create_task(server.serve(sockets=sockets)) for server, sockets in servers]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            try:
                for server, _ in servers:
                    server.should_exit = True
                # The lifespan's shutdown stops the forwarder before the servers finish.
                await asyncio.gather(*tasks)
                for signum in (signal.SIGTERM, signal.SIGINT):
                    loop.remove_signal_handler(signum)
                if delivery is not None:
                    await delivery.aclose()
                if writer is not None:
                    app.state.factory.ticket_writes = None
                    await writer.aclose()
            finally:
                if peer is not None:
                    # Closing waits on a client build that may be running in a worker thread.
                    await asyncio.to_thread(peer.close)
        if not stopping and not all(server.started for server, _ in servers):
            raise SystemExit(STARTUP_FAILURE)
