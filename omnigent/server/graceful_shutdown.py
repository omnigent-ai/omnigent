"""Graceful ASGI-server shutdown shared by every launcher.

``omnigent server`` and the deploy entrypoints must shut down the same way on
``SIGTERM``: drain in-flight SSE session streams, then bound uvicorn's graceful
wait so one held stream can't keep the process alive until the orchestrator
``SIGKILL``s it. This shared home sits next to
:func:`omnigent.util.tunnel_limits.uvicorn_tunnel_kwargs` so the launchers can't
drift from ``omnigent server``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from typing import TYPE_CHECKING

import uvicorn.server
from uvicorn.main import STARTUP_FAILURE

if TYPE_CHECKING:
    import asyncio
    import socket

    from omnigent.server.https_listener import HttpsListener

logger = logging.getLogger(__name__)

# Seconds uvicorn waits for active connections after SIGTERM before
# force-closing them. SSE streams drain themselves in
# ShutdownSignalingServer.shutdown(), so this window mainly covers WebSocket
# tunnels. Overridable via OMNIGENT_SERVER_SHUTDOWN_TIMEOUT_S.
SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S_DEFAULT = 5
SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S = int(
    os.environ.get(
        "OMNIGENT_SERVER_SHUTDOWN_TIMEOUT_S",
        str(SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S_DEFAULT),
    )
)


class ShutdownSignalingServer(uvicorn.server.Server):
    """uvicorn.Server that drains SSE subscribers before the graceful wait.

    ``Server.shutdown()`` runs in order: (1) close sockets, (2)
    ``asyncio.wait_for(_wait_tasks_to_complete(), timeout=…)``, (3) force-cancel
    remaining tasks on timeout, (4) run the ASGI lifespan shutdown. The lifespan
    ``finally`` (step 4) is too late: SSE generators waiting on a heartbeat are
    already force-cancelled at step 3 (spurious ``CancelledError``). Draining
    before step 2 lets them exit cleanly within the graceful window.

    An optional :class:`~omnigent.server.https_listener.HttpsListener` serves the
    same app over HTTPS/HTTP-2. It starts once uvicorn's lifespan startup has
    finished. On shutdown both ports stop accepting, then HTTPS drains before
    uvicorn's own drain and lifespan shutdown, sharing one graceful window.
    """

    def __init__(
        self, config: uvicorn.Config, *, https_listener: HttpsListener | None = None
    ) -> None:
        super().__init__(config)
        self._https_listener = https_listener
        self._https_task: asyncio.Task[None] | None = None
        self._https_failure_logged = False

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        import asyncio

        await super().startup(sockets)
        if self._https_listener is None:
            return
        if self.should_exit:
            self._https_listener.close()
            return
        self._https_task = asyncio.create_task(
            self._https_listener.serve(self.lifespan.state), name="omnigent-https-listener"
        )
        self._https_task.add_done_callback(self._on_https_listener_done)

    def _on_https_listener_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() or self.should_exit:
            return
        # The HTTPS origin is what the browser uses; without it the server
        # is not doing its job, so stop rather than serve plain HTTP alone.
        logger.error("HTTPS listener stopped unexpectedly", exc_info=task.exception())
        self._https_failure_logged = True
        self.should_exit = True

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        import asyncio

        from omnigent.runtime import session_stream
        from omnigent.server import shutdown_state

        # The runner tunnels close next; their disconnect handlers must
        # read that loss as ours, not as the runners dying.
        shutdown_state.mark_server_shutting_down()
        session_stream.shutdown_all()
        if self._https_listener is not None:
            self._https_listener.request_stop()
        # Yield so streams consume the sentinel and exit before transports
        # close; without this pause the generators write to an already-closing
        # transport and connections linger past the graceful window.
        await asyncio.sleep(0)
        if (
            self._https_listener is not None
            and self._https_task is not None
            and not self._https_failure_logged
        ):
            await self._drain_https(self._https_listener, self._https_task, sockets)
        await super().shutdown(sockets)

    async def _drain_https(
        self,
        listener: HttpsListener,
        task: asyncio.Task[None],
        sockets: list[socket.socket] | None,
    ) -> None:
        """Drain HTTPS with the plain port already closed, inside one shared window.

        The lifespan shutdown at the end of uvicorn's own shutdown must outlive
        HTTPS requests, so the drains run in sequence and uvicorn gets only the
        time the HTTPS drain left over.
        """
        import asyncio

        for plain_server in self.servers:
            plain_server.close()
        for sock in sockets or []:
            sock.close()
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            await listener.wait_stopped(task)
        except Exception:
            logger.exception("HTTPS listener failed during shutdown")
        window = self.config.timeout_graceful_shutdown
        if window is not None:
            self.config.timeout_graceful_shutdown = max(0, int(window - (loop.time() - started)))


def serve(config: uvicorn.Config) -> None:
    """Run ``config`` through :class:`ShutdownSignalingServer` with ``uvicorn.run()``'s
    exit contract: Ctrl-C exits quietly, and a failed ASGI lifespan startup exits
    ``STARTUP_FAILURE`` (3) so failure-only restart policies bring the server back.
    """
    server = ShutdownSignalingServer(config)
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    if not server.started:
        sys.exit(STARTUP_FAILURE)
