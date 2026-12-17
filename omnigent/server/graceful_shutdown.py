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
import os
import sys
from typing import TYPE_CHECKING

import uvicorn.server
from uvicorn.main import STARTUP_FAILURE

if TYPE_CHECKING:
    import socket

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

    With *default_executor_workers*, :meth:`serve` first sizes the loop's
    default executor (see :mod:`omnigent.server.default_executor`).
    """

    def __init__(
        self, config: uvicorn.Config, *, default_executor_workers: int | None = None
    ) -> None:
        super().__init__(config)
        self._default_executor_workers = default_executor_workers

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        if self._default_executor_workers is not None:
            from omnigent.server.default_executor import install_server_default_executor

            install_server_default_executor(self._default_executor_workers)
        await super().serve(sockets)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        import asyncio

        from omnigent.runtime import session_stream
        from omnigent.server import shutdown_state

        # The runner tunnels close next; their disconnect handlers must
        # read that loss as ours, not as the runners dying.
        shutdown_state.mark_server_shutting_down()
        session_stream.shutdown_all()
        # Yield so streams consume the sentinel and exit before transports
        # close; without this pause the generators write to an already-closing
        # transport and connections linger past the graceful window.
        await asyncio.sleep(0)
        await super().shutdown(sockets)


def serve(config: uvicorn.Config, *, default_executor_workers: int | None = None) -> None:
    """Run ``config`` through :class:`ShutdownSignalingServer` with ``uvicorn.run()``'s
    exit contract: Ctrl-C exits quietly, and a failed ASGI lifespan startup exits
    ``STARTUP_FAILURE`` (3) so failure-only restart policies bring the server back.
    *default_executor_workers* sizes the loop's default executor, e.g. from
    :func:`omnigent.server.default_executor.server_threadpool_max_workers`.
    """
    server = ShutdownSignalingServer(config, default_executor_workers=default_executor_workers)
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    if not server.started:
        sys.exit(STARTUP_FAILURE)
