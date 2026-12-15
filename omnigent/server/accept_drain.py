"""Accept every queued connection on each loop wake under uvloop.

uvloop's bundled libuv (1.48 in uvloop 0.22, still so in 1.53) calls
``accept()`` once per readiness event: ``uv__server_io`` takes one connection
and returns to the loop. While the loop is busy, each iteration takes one new
connection off the listen queue, so a burst of N fresh connections (browser
reconnects, WebSocket upgrades, runner and host tunnels after a restart) waits
N busy iterations to be accepted, seconds under load, even though timer lag
looks fine. Stdlib asyncio drains up to ``backlog`` connections per wake.

:class:`AcceptDrainingServer` restores that behind the default-off
``accept_drain`` feature (``follows`` ``serving_capacity``). After uvicorn
starts listening it watches a duplicate of each listening socket. Each time
that socket is readable it reads the feature live:

- **on:** accept until the queue is empty (at most ``backlog`` per wake),
  handing each socket to the loop with ``connect_accepted_socket`` and
  uvicorn's own protocol, the same transport uvicorn's server would create;
- **off:** return at once. No accept, task or timer; uvicorn's own listener
  keeps accepting one connection per wake, exactly as without this class.

Turning the feature on or off takes effect at the next readiness event, with
no restart. The listener itself is unchanged: no extra sockets, no
``SO_REUSEPORT``, no thread.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import socket
from typing import TYPE_CHECKING, Any

import uvicorn.server

from omnigent.server.feature_flags import Feature, serving_feature_enabled

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

# asyncio's base_events.ACCEPT_RETRY_DELAY: pause after running out of fds.
_RESOURCE_RETRY_DELAY_S = 1.0
_RESOURCE_ERRNOS = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})
# Bound on waiting for in-flight handoffs at shutdown; each settles within a
# loop iteration or two.
_HANDOFF_SETTLE_TIMEOUT_S = 1.0


def _is_uvloop(loop: asyncio.AbstractEventLoop) -> bool:
    return type(loop).__module__.split(".", 1)[0] == "uvloop"


class _ListenQueueDrain:
    """Accept everything queued on one listening socket each time it is readable."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        listener_fd: int,
        protocol_factory: Callable[[], asyncio.Protocol],
        max_per_wake: int,
    ) -> None:
        self._loop = loop
        self._protocol_factory = protocol_factory
        self._max_per_wake = max(1, max_per_wake)
        # A second descriptor for the same listening socket, so the reader
        # never touches the descriptor uvloop's server owns, and closing ours
        # leaves that listener open.
        self._sock = socket.socket(fileno=os.dup(listener_fd))
        self._pending: set[asyncio.Task[Any]] = set()
        self._retry: asyncio.TimerHandle | None = None
        self._closed = False
        try:
            self._sock.setblocking(False)
            loop.add_reader(self._sock.fileno(), self._on_readable)
        except BaseException:
            self._sock.close()
            raise

    def _on_readable(self) -> None:
        if not serving_feature_enabled(Feature.ACCEPT_DRAIN):
            # Off: leave the connection to uvicorn's own listener.
            return
        for _ in range(self._max_per_wake):
            try:
                conn, _addr = self._sock.accept()
            except (BlockingIOError, InterruptedError):
                return
            except ConnectionAbortedError:
                continue
            except OSError as exc:
                if exc.errno not in _RESOURCE_ERRNOS:
                    raise
                # Out of descriptors: pause like asyncio (uvloop's listener
                # keeps libuv's EMFILE handling). One timer, cancelled on close.
                logger.warning("accept drain paused for %.0f s: %s", _RESOURCE_RETRY_DELAY_S, exc)
                self._loop.remove_reader(self._sock.fileno())
                self._retry = self._loop.call_later(_RESOURCE_RETRY_DELAY_S, self._resume)
                return
            self._hand_off(conn)

    def _hand_off(self, conn: socket.socket) -> None:
        conn.setblocking(False)
        task = self._loop.create_task(
            self._loop.connect_accepted_socket(self._protocol_factory, conn)
        )
        self._pending.add(task)
        task.add_done_callback(lambda done: self._handed_off(done, conn))

    def _handed_off(self, task: asyncio.Task[Any], conn: socket.socket) -> None:
        self._pending.discard(task)
        if task.cancelled() or task.exception() is not None:
            # The transport never took the socket (e.g. the protocol factory
            # raised); close it so the client sees a reset, not a hang.
            if not task.cancelled():
                logger.warning("accepted connection dropped: %r", task.exception())
            conn.close()

    def _resume(self) -> None:
        self._retry = None
        if not self._closed:
            self._loop.add_reader(self._sock.fileno(), self._on_readable)

    def close(self) -> list[asyncio.Task[Any]]:
        """Stop accepting; return the handoffs still in flight."""
        if not self._closed:
            self._closed = True
            if self._retry is not None:
                self._retry.cancel()
                self._retry = None
            self._loop.remove_reader(self._sock.fileno())
            self._sock.close()
        return list(self._pending)


class AcceptDrainingServer(uvicorn.server.Server):
    """uvicorn.Server whose listeners can accept every queued connection per loop wake.

    Only uvloop needs it (see the module docstring); on other loops or with TLS
    it adds nothing, and with ``accept_drain`` off it does no accept work.
    Connections it accepts run uvicorn's protocol on the same loop, so
    ``limit_concurrency``, keep-alive and graceful shutdown treat them the same.
    """

    _accept_drains: list[_ListenQueueDrain]

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        self._accept_drains = []
        await super().startup(sockets=sockets)
        if not self.started or self.config.ssl is not None:
            return
        loop = asyncio.get_running_loop()
        if not _is_uvloop(loop):
            return
        config = self.config
        protocol_class: Callable[..., asyncio.Protocol] = config.http_protocol_class

        def create_protocol() -> asyncio.Protocol:
            # Same arguments uvicorn's startup() passes for its own listeners.
            return protocol_class(
                config=config,
                server_state=self.server_state,
                app_state=self.lifespan.state,
                _loop=loop,
            )

        try:
            for server in self.servers:
                for listener in server.sockets or ():
                    self._accept_drains.append(
                        _ListenQueueDrain(loop, listener.fileno(), create_protocol, config.backlog)
                    )
        except Exception:
            # uvicorn is already serving; an attach failure (e.g. no descriptor
            # left for the dup) must not fail startup. Serve without the drain.
            logger.warning(
                "accept drain unavailable; using uvicorn's listener only", exc_info=True
            )
            for drain in self._accept_drains:
                drain.close()
            self._accept_drains = []

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        # Close the dups first (they'd keep the listener open), then let
        # in-flight handoffs register so uvicorn's shutdown closes them too.
        pending = [task for drain in getattr(self, "_accept_drains", ()) for task in drain.close()]
        self._accept_drains = []
        if pending:
            await asyncio.wait(pending, timeout=_HANDOFF_SETTLE_TIMEOUT_S)
        await super().shutdown(sockets)
