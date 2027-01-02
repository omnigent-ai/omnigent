"""Server side of the host desktop viewer: tickets, admission limits and the splice.

A browser attach mints a single-use ticket bound to one host connection and
sends it to the host in ``host.desktop_open``. The host's data socket presents
the ticket, and the server splices the two sockets byte for byte. See
``designs/DESKTOP_VIEWER.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from starlette.websockets import WebSocket

_logger = logging.getLogger(__name__)

TICKET_TTL_S: Final = 30.0
RECHECK_INTERVAL_S: Final = 5.0

WS_CLOSE_DESKTOP_FORBIDDEN: Final = 4403
WS_CLOSE_DESKTOP_NOT_FOUND: Final = 4404
WS_CLOSE_DESKTOP_RETRY: Final = 4408
WS_CLOSE_DESKTOP_FELL_BEHIND: Final = 4413
WS_CLOSE_DESKTOP_BUSY: Final = 4429
WS_CLOSE_DESKTOP_UNSUPPORTED: Final = 4501
WS_CLOSE_DESKTOP_VNC_UNREACHABLE: Final = 4502
WS_CLOSE_DESKTOP_HOST_OFFLINE: Final = 4503


@dataclass(eq=False)
class PendingDesktopAttach:
    """One browser attach waiting for, then joined to, its host data socket.

    :param connection: The host connection the ticket was minted for.
    :param owner: Identity the data socket must authenticate as.
    """

    attach_id: str
    host_id: str
    connection: object
    owner: str | None
    expires_at: float
    data_socket: Any = None
    data_ready: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    abandoned: bool = False
    live: bool = False

    def deliver(self, socket: Any) -> bool:
        """Hand the accepted data socket to the waiting attach; ``False`` once it gave up."""
        if self.abandoned or self.data_socket is not None:
            return False
        self.data_socket = socket
        self.data_ready.set()
        return True


class DesktopTicketStore:
    """Per-replica tickets plus pending and live counts per host."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, PendingDesktopAttach] = {}
        self._pending: dict[str, set[PendingDesktopAttach]] = {}
        self._live: dict[str, set[PendingDesktopAttach]] = {}

    def _prune(self) -> None:
        now = self._clock()
        for ticket, pending in list(self._tickets.items()):
            if pending.expires_at <= now:
                del self._tickets[ticket]
                self._drop_pending(pending)

    def _drop_pending(self, pending: PendingDesktopAttach) -> None:
        waiting = self._pending.get(pending.host_id)
        if waiting is not None:
            waiting.discard(pending)
            if not waiting:
                del self._pending[pending.host_id]

    def pending_count(self, host_id: str) -> int:
        """Attaches for *host_id* still waiting for their data socket."""
        with self._lock:
            self._prune()
            return len(self._pending.get(host_id, ()))

    def admit(self, host_id: str, *, max_pending: int, max_live: int) -> bool:
        """Whether *host_id* has room for one more attach."""
        with self._lock:
            self._prune()
            return (
                len(self._pending.get(host_id, ())) < max_pending
                and len(self._live.get(host_id, ())) < max_live
            )

    def mint(
        self, *, host_id: str, connection: object, owner: str | None
    ) -> tuple[str, PendingDesktopAttach]:
        """Mint a ticket for a new pending attach on *connection*."""
        ticket = secrets.token_urlsafe(32)
        pending = PendingDesktopAttach(
            attach_id=uuid.uuid4().hex,
            host_id=host_id,
            connection=connection,
            owner=owner,
            expires_at=self._clock() + TICKET_TTL_S,
        )
        with self._lock:
            self._prune()
            self._tickets[ticket] = pending
            self._pending.setdefault(host_id, set()).add(pending)
        return ticket, pending

    def consume(
        self, ticket: str, *, host_id: str, connection: object | None, owner: str | None
    ) -> PendingDesktopAttach | None:
        """Take a ticket presented by a data socket, or ``None`` if it doesn't match."""
        with self._lock:
            self._prune()
            pending = self._tickets.get(ticket)
            if (
                pending is None
                or pending.host_id != host_id
                or pending.connection is not connection
                or pending.owner != owner
            ):
                return None
            del self._tickets[ticket]
            return pending

    def abandon(self, pending: PendingDesktopAttach) -> None:
        """Give up on *pending*: its ticket no longer works and its slot frees."""
        with self._lock:
            pending.abandoned = True
            for ticket, held in list(self._tickets.items()):
                if held is pending:
                    del self._tickets[ticket]
            self._drop_pending(pending)

    def go_live(self, pending: PendingDesktopAttach, *, max_live: int) -> bool:
        """Move *pending* from waiting to streaming, if the host has a viewer slot."""
        with self._lock:
            self._drop_pending(pending)
            live = self._live.setdefault(pending.host_id, set())
            if len(live) >= max_live:
                if not live:
                    del self._live[pending.host_id]
                return False
            live.add(pending)
            pending.live = True
            return True

    def end_live(self, pending: PendingDesktopAttach) -> None:
        """Release *pending*'s viewer slot."""
        with self._lock:
            live = self._live.get(pending.host_id)
            if live is not None:
                live.discard(pending)
                if not live:
                    del self._live[pending.host_id]
            pending.live = False


# How long a closing stream keeps sending what it already buffered for the browser.
_FLUSH_ON_CLOSE_S: Final = 2.0


class DesktopBufferOverflow(Exception):
    """A peer stopped draining and its direction's buffer filled."""


class DesktopByteBuffer:
    """FIFO of messages bounded by total bytes; overflowing raises, never drops."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._size = 0
        self._chunks: deque[bytes] = deque()
        self._closed = False
        self._ready = asyncio.Event()

    def put(self, data: bytes) -> None:
        """Queue *data*; raises :class:`DesktopBufferOverflow` past the limit."""
        if self._size + len(data) > self._limit:
            raise DesktopBufferOverflow
        self._chunks.append(data)
        self._size += len(data)
        self._ready.set()

    async def get(self) -> bytes | None:
        """Next message, or ``None`` once closed and empty."""
        while not self._chunks:
            if self._closed:
                return None
            self._ready.clear()
            await self._ready.wait()
        data = self._chunks.popleft()
        self._size -= len(data)
        return data

    def close(self) -> None:
        """End the stream after what is already queued."""
        self._closed = True
        self._ready.set()


@dataclass(frozen=True)
class SpliceEnd:
    """How a desktop stream ended, as sent to each side."""

    browser_code: int
    browser_reason: str
    data_code: int
    data_reason: str


async def pump_receive(socket: WebSocket, buffer: DesktopByteBuffer) -> tuple[int, str]:
    """
    Read binary messages from *socket* into *buffer* until it closes.

    :returns: The peer's close ``(code, reason)``; ``(1003, ...)`` for a text message.
    :raises DesktopBufferOverflow: When the other side stopped draining.
    """
    try:
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                return int(message.get("code") or 1000), str(message.get("reason") or "")
            data = message.get("bytes")
            if data is None:
                return 1003, "binary messages only"
            buffer.put(data)
    finally:
        buffer.close()


async def _drain(buffer: DesktopByteBuffer, sink: WebSocket) -> None:
    while (chunk := await buffer.get()) is not None:
        await sink.send_bytes(chunk)


async def _recheck(
    still_allowed: Callable[[], Awaitable[tuple[int, str] | None]], interval_s: float
) -> tuple[int, str]:
    while True:
        await asyncio.sleep(interval_s)
        try:
            verdict = await still_allowed()
        except Exception:
            # Can't confirm the viewer may still watch: end cleanly rather than abort.
            _logger.warning("Desktop stream re-check failed; closing the stream", exc_info=True)
            return 1011, "desktop stream ended"
        if verdict is not None:
            return verdict


def _browser_close_for_host(code: int, reason: str) -> tuple[int, str]:
    if 4000 <= code <= 4999:
        return code, reason
    return (1000 if code in (1000, 1001) else 1011), "desktop stream ended"


async def _close(socket: WebSocket, code: int, reason: str) -> None:
    with contextlib.suppress(Exception):
        await socket.close(code=code, reason=reason)


async def splice_desktop_streams(
    browser: WebSocket,
    data: WebSocket,
    *,
    browser_reader: asyncio.Task[tuple[int, str]],
    browser_to_host: DesktopByteBuffer,
    buffer_bytes: int,
    still_allowed: Callable[[], Awaitable[tuple[int, str] | None]],
    recheck_interval_s: float = RECHECK_INTERVAL_S,
) -> SpliceEnd:
    """
    Relay binary messages between *browser* and *data* until either ends.

    *browser_reader* is already filling *browser_to_host*, so bytes the browser
    sent before the data socket arrived are kept. Each direction is bounded by
    bytes; a full buffer closes the stream rather than dropping RFB bytes.

    :param still_allowed: Re-checked every *recheck_interval_s*; a returned
        ``(code, reason)`` closes both sockets with it.
    :returns: The close each side was sent.
    """
    host_to_browser = DesktopByteBuffer(buffer_bytes)
    data_reader = asyncio.create_task(pump_receive(data, host_to_browser))
    to_data = asyncio.create_task(_drain(browser_to_host, data))
    to_browser = asyncio.create_task(_drain(host_to_browser, browser))
    watchdog = asyncio.create_task(_recheck(still_allowed, recheck_interval_s))
    tasks = {browser_reader, data_reader, to_data, to_browser, watchdog}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        end = await _decide_end(done, browser_reader, data_reader, to_browser, watchdog)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
    await _close(data, end.data_code, end.data_reason)
    await _close(browser, end.browser_code, end.browser_reason)
    return end


async def _decide_end(
    done: set[asyncio.Task[Any]],
    browser_reader: asyncio.Task[tuple[int, str]],
    data_reader: asyncio.Task[tuple[int, str]],
    to_browser: asyncio.Task[None],
    watchdog: asyncio.Task[tuple[int, str]],
) -> SpliceEnd:
    def both(code: int, reason: str) -> SpliceEnd:
        return SpliceEnd(code, reason, code, reason)

    for task in done:
        if isinstance(task.exception(), DesktopBufferOverflow):
            return both(WS_CLOSE_DESKTOP_FELL_BEHIND, "desktop stream fell behind")
    if watchdog in done:
        return both(*watchdog.result())
    if browser_reader in done:
        if browser_reader.exception() is not None:
            return SpliceEnd(1011, "desktop stream ended", 1000, "viewer left")
        code, reason = browser_reader.result()
        if code == 1003:
            return SpliceEnd(code, reason, 1000, "viewer left")
        return SpliceEnd(1000, "", 1000, "viewer left")
    if data_reader in done and data_reader.exception() is None:
        # Let what the host already sent (e.g. its last frame) reach the browser.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(to_browser), _FLUSH_ON_CLOSE_S)
        code, reason = _browser_close_for_host(*data_reader.result())
        return SpliceEnd(code, reason, 1000, "")
    if to_browser in done:
        return SpliceEnd(1000, "", 1000, "viewer left")
    # A send to the host failed, or an unexpected error.
    return SpliceEnd(1011, "desktop stream ended", 1011, "desktop stream ended")
