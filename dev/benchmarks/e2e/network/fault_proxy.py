"""TCP-level fault-injection proxy for the network benchmark.

A :class:`FaultProxy` listens on a loopback port and forwards every accepted
connection to one upstream ``host:port``. Per direction it can add one-way
latency, random jitter (order-preserving), and a bandwidth cap shared by all
connections of that proxy (one simulated link). It can also:

- ``blackhole(seconds)``: stop moving bytes in both directions (and hold new
  connections) — a silent partition. Bytes are neither read nor delivered, so
  the sender's TCP send buffer fills like it would during real packet loss.
  On restore, held data flows again (TCP survives a short partition), unless
  ``then_reset=True``, which RSTs every connection held during the partition
  (a NAT/Wi-Fi rebinding: the old 5-tuple is dead).
- ``reset_all()``: RST every live connection (SO_LINGER 0 + abort).

Caveat (SIMULATED): during a blackhole the proxy still completes the TCP
handshake for new connections, because the kernel accepts them; a real
partition would leave the SYN unanswered. The client then waits on its first
response instead of on ``connect()``.

:class:`ProxyHub` runs any number of proxies on a dedicated event-loop thread,
so proxy timing is never perturbed by the benchmark's own loop, and exposes a
thread-safe control API. ``python -m dev.benchmarks.e2e.network.fault_proxy``
runs one proxy standalone with a tiny HTTP control endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import random
import socket
import struct
import threading
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

_READ_CHUNK = 64 * 1024


@dataclass
class LinkConfig:
    """Live-tunable link shape. Read on every chunk, so changes apply at once.

    :param up_ms: One-way delay client -> upstream (ms).
    :param down_ms: One-way delay upstream -> client (ms).
    :param jitter_ms: Extra uniform ``[0, jitter_ms]`` delay per chunk; delivery
        order is preserved (a TCP stream cannot reorder).
    :param bandwidth_bps: Per-direction link cap in bits/s shared by all of this
        proxy's connections; ``0`` means unlimited.
    """

    up_ms: float = 0.0
    down_ms: float = 0.0
    jitter_ms: float = 0.0
    bandwidth_bps: float = 0.0

    def set_rtt(self, rtt_ms: float) -> None:
        self.up_ms = self.down_ms = rtt_ms / 2.0


@dataclass
class _Link:
    """Serialization state of one direction of the simulated link."""

    free_at: float = 0.0


@dataclass
class ProxyStats:
    accepted: int = 0
    live: int = 0
    reset: int = 0
    bytes_up: int = 0
    bytes_down: int = 0


class _Conn:
    def __init__(
        self,
        proxy: FaultProxy,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        self.proxy = proxy
        self.client_reader = client_reader
        self.client_writer = client_writer
        self.upstream_writer: asyncio.StreamWriter | None = None
        self.tasks: list[asyncio.Task[None]] = []
        self.held_during_blackhole = False
        self.conn_id = 0
        self.cls: str | None = None

    def writers(self) -> list[asyncio.StreamWriter]:
        return [w for w in (self.client_writer, self.upstream_writer) if w is not None]


def _rst(writer: asyncio.StreamWriter) -> None:
    """Close *writer*'s socket with an RST instead of a FIN."""
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()


def classify(first_chunk: bytes) -> str:
    """Name a connection's kind from its first request (path or User-Agent)."""
    if b" /v1/runners/" in first_chunk[:200] or b"omnigent-runner" in first_chunk:
        return "runner"
    if b" /v1/hosts/" in first_chunk[:200] or b"omnigent-host" in first_chunk:
        return "host"
    return "other"


class FaultProxy:
    """One listening port forwarding to one upstream, with injectable faults."""

    def __init__(self, name: str, upstream_host: str, upstream_port: int) -> None:
        self.name = name
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.config = LinkConfig()
        self.stats = ProxyStats()
        self.port = 0
        self._server: asyncio.base_events.Server | None = None
        self._conns: set[_Conn] = set()
        self._blocked: set[str] = set()
        self._changed = asyncio.Event()
        self._links = {"up": _Link(), "down": _Link()}
        self._blackhole_task: asyncio.Task[None] | None = None
        # When a list, every delivered chunk is appended as
        # (monotonic_t, conn_id, direction, nbytes, printable head).
        self.trace: list[tuple[float, int, str, int, str]] | None = None
        self._next_conn_id = 0

    # ── lifecycle ────────────────────────────────────────────

    async def start(self, listen_port: int = 0) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", listen_port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for conn in list(self._conns):
            for writer in conn.writers():
                writer.transport.abort()
            for task in conn.tasks:
                task.cancel()

    # ── faults ───────────────────────────────────────────────
    #
    # ``classes`` narrows a fault to connections of a kind, classified from the
    # first request on the connection (see :func:`classify`): ``"runner"``
    # (runner tunnel + runner HTTP), ``"host"`` (host tunnel + host HTTP), or
    # ``"other"``. ``None`` means every connection.

    def _is_blocked(self, cls: str | None) -> bool:
        return "*" in self._blocked or (cls is not None and cls in self._blocked)

    async def _wait_open(self, cls: str | None) -> None:
        while self._is_blocked(cls):
            await self._changed.wait()

    def _notify(self) -> None:
        old, self._changed = self._changed, asyncio.Event()
        old.set()

    @property
    def blackholed(self) -> bool:
        return bool(self._blocked)

    async def blackhole(
        self, seconds: float | None, *, classes: list[str] | None = None, then_reset: bool = False
    ) -> None:
        """Freeze matching traffic; auto-restore after *seconds* (``None`` = until restore())."""
        keys = set(classes) if classes else {"*"}
        self._blocked |= keys
        for conn in self._conns:
            if self._is_blocked(conn.cls):
                conn.held_during_blackhole = True
        if seconds is not None:

            async def _later() -> None:
                await asyncio.sleep(seconds)
                await self.restore(classes=classes, then_reset=then_reset)

            self._blackhole_task = asyncio.create_task(_later())

    async def restore(self, *, classes: list[str] | None = None, then_reset: bool = False) -> None:
        keys = set(classes) if classes else {"*"}
        for conn in list(self._conns):
            if conn.held_during_blackhole and ("*" in keys or conn.cls in keys):
                if then_reset:
                    self._reset_conn(conn)
                conn.held_during_blackhole = False
        self._blocked -= keys
        self._notify()

    async def reset_all(self, *, classes: list[str] | None = None) -> int:
        conns = [c for c in self._conns if not classes or c.cls in classes]
        for conn in conns:
            self._reset_conn(conn)
        return len(conns)

    def _reset_conn(self, conn: _Conn) -> None:
        for writer in conn.writers():
            _rst(writer)
        for task in conn.tasks:
            task.cancel()
        self.stats.reset += 1

    # ── data path ────────────────────────────────────────────

    async def _handle(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        conn = _Conn(self, client_reader, client_writer)
        self._next_conn_id += 1
        conn.conn_id = self._next_conn_id
        self._conns.add(conn)
        self.stats.accepted += 1
        self.stats.live += 1
        try:
            # A partitioned link cannot complete the upstream leg either.
            await self._wait_open(None)
            # The first bytes name the connection's kind (runner/host/other).
            first = await client_reader.read(_READ_CHUNK)
            if not first:
                return
            conn.cls = classify(first)
            if self._is_blocked(conn.cls):
                conn.held_during_blackhole = True
            await self._wait_open(conn.cls)
            # Connection setup costs one RTT (SYN/SYN-ACK) on a real network.
            await asyncio.sleep((self.config.up_ms + self.config.down_ms) / 1000.0)
            try:
                upstream_reader, upstream_writer = await asyncio.open_connection(
                    self.upstream_host, self.upstream_port
                )
            except OSError:
                _rst(client_writer)
                return
            conn.upstream_writer = upstream_writer
            up = asyncio.create_task(self._pipe(client_reader, upstream_writer, "up", conn, first))
            down = asyncio.create_task(self._pipe(upstream_reader, client_writer, "down", conn))
            conn.tasks = [up, down]
            # Either direction erroring tears the whole connection down; a clean
            # EOF only half-closes (handled inside _pipe).
            await asyncio.gather(up, down, return_exceptions=True)
        except (asyncio.CancelledError, ConnectionError, OSError):
            pass
        finally:
            self._conns.discard(conn)
            self.stats.live -= 1
            for writer in conn.writers():
                with contextlib.suppress(Exception):
                    writer.close()

    def _delay_s(self, direction: str) -> float:
        cfg = self.config
        base = cfg.up_ms if direction == "up" else cfg.down_ms
        if cfg.jitter_ms > 0:
            base += random.uniform(0.0, cfg.jitter_ms)
        return base / 1000.0

    async def _pipe(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        direction: str,
        conn: _Conn,
        initial: bytes = b"",
    ) -> None:
        queue: asyncio.Queue[tuple[float, bytes] | None] = asyncio.Queue()
        link = self._links[direction]

        async def _ingest() -> None:
            last_deliver = 0.0
            pending = initial
            while True:
                await self._wait_open(conn.cls)
                data, pending = (
                    (pending, b"") if pending else (await reader.read(_READ_CHUNK), b"")
                )
                if not data:
                    await queue.put(None)
                    return
                now = time.monotonic()
                sent_at = now
                bps = self.config.bandwidth_bps
                if bps > 0:
                    start = max(now, link.free_at)
                    link.free_at = start + len(data) * 8 / bps
                    sent_at = link.free_at
                deliver = max(sent_at + self._delay_s(direction), last_deliver)
                last_deliver = deliver
                await queue.put((deliver, data))

        ingest = asyncio.create_task(_ingest())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    with contextlib.suppress(OSError, RuntimeError):
                        if writer.can_write_eof():
                            writer.write_eof()
                    return
                deliver, data = item
                wait = deliver - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                await self._wait_open(conn.cls)
                writer.write(data)
                await writer.drain()
                if self.trace is not None:
                    head = data[:60].decode("latin-1")
                    head = "".join(ch if 32 <= ord(ch) < 127 else "." for ch in head)
                    self.trace.append((time.monotonic(), conn.conn_id, direction, len(data), head))
                if direction == "up":
                    self.stats.bytes_up += len(data)
                else:
                    self.stats.bytes_down += len(data)
        except (ConnectionError, OSError):
            # Propagate an abrupt close to the other leg.
            for other in self._writers_of(writer):
                other.transport.abort()
            raise
        finally:
            ingest.cancel()

    def _writers_of(self, writer: asyncio.StreamWriter) -> list[asyncio.StreamWriter]:
        for conn in self._conns:
            if writer in conn.writers():
                return conn.writers()
        return []


class ProxyHub:
    """Runs proxies on a private event-loop thread; every method is thread-safe."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self.proxies: dict[str, FaultProxy] = {}

    def _call(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=30)

    def add(self, name: str, upstream_host: str, upstream_port: int) -> FaultProxy:
        proxy = FaultProxy(name, upstream_host, upstream_port)
        self._call(proxy.start())
        self.proxies[name] = proxy
        return proxy

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.proxies[name].port}"

    def _each(self, names: list[str] | None) -> list[FaultProxy]:
        return [self.proxies[n] for n in (names or list(self.proxies))]

    def set_link(
        self,
        names: list[str] | None = None,
        *,
        rtt_ms: float | None = None,
        jitter_ms: float | None = None,
        bandwidth_bps: float | None = None,
    ) -> None:
        def _apply() -> None:
            for proxy in self._each(names):
                if rtt_ms is not None:
                    proxy.config.set_rtt(rtt_ms)
                if jitter_ms is not None:
                    proxy.config.jitter_ms = jitter_ms
                if bandwidth_bps is not None:
                    proxy.config.bandwidth_bps = bandwidth_bps

        self._loop.call_soon_threadsafe(_apply)

    def blackhole(
        self,
        names: list[str] | None,
        seconds: float | None,
        *,
        classes: list[str] | None = None,
        then_reset: bool = False,
    ) -> None:
        async def _go() -> None:
            for proxy in self._each(names):
                await proxy.blackhole(seconds, classes=classes, then_reset=then_reset)

        self._call(_go())

    def restore(
        self,
        names: list[str] | None = None,
        *,
        classes: list[str] | None = None,
        then_reset: bool = False,
    ) -> None:
        async def _go() -> None:
            for proxy in self._each(names):
                await proxy.restore(classes=classes, then_reset=then_reset)

        self._call(_go())

    def reset_all(
        self, names: list[str] | None = None, *, classes: list[str] | None = None
    ) -> int:
        async def _go() -> int:
            return sum([await proxy.reset_all(classes=classes) for proxy in self._each(names)])

        return int(self._call(_go()))

    def stats(self) -> dict[str, dict[str, Any]]:
        return {
            name: {
                **p.stats.__dict__,
                "live_now": len(p._conns),
                "live_by_class": {
                    cls: sum(1 for c in p._conns if c.cls == cls)
                    for cls in ("runner", "host", "other")
                },
            }
            for name, p in self.proxies.items()
        }

    def close(self) -> None:
        async def _go() -> None:
            for proxy in self.proxies.values():
                await proxy.stop()

        with contextlib.suppress(Exception):
            self._call(_go())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)


# ── standalone mode ──────────────────────────────────────────


async def _control_server(proxy: FaultProxy, port: int) -> None:
    """Minimal HTTP control: GET /link?rtt_ms=&jitter_ms=&bandwidth_bps=,
    /blackhole?seconds=&then_reset=1&classes=runner,host, /restore, /reset, /stats."""
    routes: dict[str, Callable[[dict[str, list[str]]], Coroutine[Any, Any, object]]] = {}

    async def link(q: dict[str, list[str]]) -> object:
        if "rtt_ms" in q:
            proxy.config.set_rtt(float(q["rtt_ms"][0]))
        if "jitter_ms" in q:
            proxy.config.jitter_ms = float(q["jitter_ms"][0])
        if "bandwidth_bps" in q:
            proxy.config.bandwidth_bps = float(q["bandwidth_bps"][0])
        return proxy.config.__dict__

    async def blackhole(q: dict[str, list[str]]) -> object:
        seconds = float(q["seconds"][0]) if "seconds" in q else None
        classes = q["classes"][0].split(",") if "classes" in q else None
        await proxy.blackhole(
            seconds, classes=classes, then_reset=q.get("then_reset", ["0"])[0] == "1"
        )
        return {"blackholed": True}

    async def restore(q: dict[str, list[str]]) -> object:
        await proxy.restore(classes=q["classes"][0].split(",") if "classes" in q else None)
        return {"blackholed": False}

    async def reset(q: dict[str, list[str]]) -> object:
        classes = q["classes"][0].split(",") if "classes" in q else None
        return {"reset": await proxy.reset_all(classes=classes)}

    async def stats(_q: dict[str, list[str]]) -> object:
        return proxy.stats.__dict__

    routes.update({"/link": link, "/blackhole": blackhole, "/restore": restore, "/reset": reset})
    routes["/stats"] = stats

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line = (await reader.readline()).decode()
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass
        target = urlparse(request_line.split(" ")[1] if " " in request_line else "/")
        handler = routes.get(target.path)
        body = json.dumps(await handler(parse_qs(target.query)) if handler else {"error": "?"})
        status = "200 OK" if handler else "404 Not Found"
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode()
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", port)
    async with server:
        await server.serve_forever()


async def _main(args: argparse.Namespace) -> None:
    host, _, port = args.upstream.rpartition(":")
    proxy = FaultProxy("standalone", host or "127.0.0.1", int(port))
    proxy.config.set_rtt(args.rtt_ms)
    proxy.config.jitter_ms = args.jitter_ms
    proxy.config.bandwidth_bps = args.bandwidth_mbit * 1_000_000
    listen = await proxy.start(args.listen)
    print(f"proxy 127.0.0.1:{listen} -> {args.upstream}; control 127.0.0.1:{args.control}")
    await _control_server(proxy, args.control)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--upstream", required=True, help="host:port to forward to")
    parser.add_argument("--listen", type=int, default=0)
    parser.add_argument("--control", type=int, default=0)
    parser.add_argument("--rtt-ms", type=float, default=0.0)
    parser.add_argument("--jitter-ms", type=float, default=0.0)
    parser.add_argument("--bandwidth-mbit", type=float, default=0.0)
    asyncio.run(_main(parser.parse_args()))
