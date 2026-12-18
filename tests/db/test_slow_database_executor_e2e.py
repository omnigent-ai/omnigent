"""E2E: a slow database must not make unrelated requests queue for a thread.

Store calls run through ``asyncio.to_thread`` on the loop's default executor,
and each one holds its thread for its whole database round trip. Python sizes
that executor at ``min(32, cpu + 4)`` threads, well below the server's database
pool, so when statements slow down a burst of requests fills every thread and
every other request's store call waits in the executor's queue, once per store
call, while the event loop and the pool sit idle.

The server is real and runs on MySQL or PostgreSQL (the dialect CI lanes), with
``serving_capacity`` on, which turns on ``database_sized_executor``, and the poll
single-flight off so every flood request reaches the database. The test points
it at a TCP proxy that holds every packet bound for the database
for 100 ms, as a slow or distant database would. It measures ``GET /v1/hosts``
(one store call) alone, then while 96 clients loop on ``GET /v1/sessions``. The
hosts list must stay within 2x its unloaded latency: on a 32-thread executor it
waits for about three round trips' worth of queue ahead of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy.engine import make_url

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.loop_responsiveness import ResponsivenessProbe, rest_probe
from tests._helpers.server_runner import server_runner

_REPO = Path(__file__).resolve().parents[2]
_DATABASE_DELAY_S = 0.1
_FLOOD_CLIENTS = 96
_PROBE_SAMPLES = 10


@contextlib.contextmanager
def _delayed_database_proxy(target_host: str, target_port: int) -> Iterator[int]:
    """Forward TCP to the database, holding each client-to-database chunk for the delay.

    Chunks keep their order, so every statement's round trip gains the delay at
    the socket, as against a slow or distant database.

    :param target_host: Database host, e.g. ``"127.0.0.1"``.
    :param target_port: Database port, e.g. ``3306``.
    :returns: The proxy's loopback port.
    """
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    listen_port = 0

    async def pump(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter, delay_s: float
    ) -> None:
        pending: asyncio.Queue[tuple[float, bytes]] = asyncio.Queue()

        async def forward() -> None:
            while True:
                due, data = await pending.get()
                if not data:
                    break
                await asyncio.sleep(max(0.0, due - time.monotonic()))
                writer.write(data)
                await writer.drain()

        forwarder = asyncio.create_task(forward())
        with contextlib.suppress(ConnectionError, OSError):
            while data := await reader.read(65536):
                await pending.put((time.monotonic() + delay_s, data))
        await pending.put((0.0, b""))
        with contextlib.suppress(ConnectionError, OSError):
            await forwarder
        writer.close()

    async def handle(
        client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        try:
            db_reader, db_writer = await asyncio.open_connection(target_host, target_port)
        except OSError:
            client_writer.close()
            return
        await asyncio.gather(
            pump(client_reader, db_writer, _DATABASE_DELAY_S),
            pump(db_reader, client_writer, 0.0),
            return_exceptions=True,
        )

    async def serve() -> None:
        nonlocal listen_port
        server = await asyncio.start_server(handle, "127.0.0.1", 0, backlog=1024)
        listen_port = server.sockets[0].getsockname()[1]
        ready.set()
        async with server:
            await server.serve_forever()

    def run() -> None:
        asyncio.set_event_loop(loop)
        with contextlib.suppress(asyncio.CancelledError):
            loop.run_until_complete(serve())

    thread = threading.Thread(target=run, name="delayed-database-proxy", daemon=True)
    thread.start()
    assert ready.wait(10), "database proxy never started"
    try:
        yield listen_port
    finally:
        for task in asyncio.all_tasks(loop):
            loop.call_soon_threadsafe(task.cancel)
        thread.join(10)


@contextlib.contextmanager
def _request_flood(base_url: str, path: str, clients: int) -> Iterator[list[int]]:
    """Keep *clients* concurrent ``GET path`` loops running until the block exits.

    :returns: A one-item list holding the count of completed requests.
    """
    completed = [0]
    stop = threading.Event()

    async def flood() -> None:
        limits = httpx.Limits(max_connections=clients, max_keepalive_connections=clients)
        async with httpx.AsyncClient(
            base_url=base_url, limits=limits, timeout=120, trust_env=False
        ) as client:

            async def loop_requests() -> None:
                while not stop.is_set():
                    response = await client.get(path)
                    response.raise_for_status()
                    completed[0] += 1

            await asyncio.gather(*(loop_requests() for _ in range(clients)))

    errors: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(flood())
        except BaseException as exc:  # surfaced on the test thread
            errors.append(exc)

    thread = threading.Thread(target=run, name="request-flood", daemon=True)
    thread.start()
    try:
        yield completed
    finally:
        stop.set()
        thread.join(120)
    if errors:
        raise errors[0]


def test_slow_database_does_not_queue_unrelated_requests_for_a_thread(
    tmp_path: Path, db_uri: str
) -> None:
    url = make_url(db_uri)
    if url.get_backend_name() == "sqlite":
        pytest.skip("needs a networked database to delay; the dialect CI lanes provide one")
    SqlAlchemyConversationStore(db_uri)  # Prepare schemas as a combined server would.

    with _delayed_database_proxy(url.host or "127.0.0.1", url.port or 3306) as proxy_port:
        proxied_uri = url.set(host="127.0.0.1", port=proxy_port).render_as_string(
            hide_password=False
        )
        with (
            server_runner(
                tmp_path / "stack",
                database_uri=proxied_uri,
                server_cwd=_REPO,
                server_env={
                    "OMNIGENT_FEATURES": "serving_capacity",
                    "OMNIGENT_POLL_SINGLE_FLIGHT": "0",
                },
                server_args=["--no-open"],
            ) as stack,
            rest_probe(stack.base_url, "/v1/hosts") as list_hosts,
            ResponsivenessProbe(list_hosts, interval_s=0.05, name="hosts-probe") as probe,
        ):
            # Unloaded: the pool's connections are open, so each call is one
            # delayed round trip plus the pool's pre-ping.
            probe.wait_for_samples(_PROBE_SAMPLES)
            started = probe.mark()
            probe.wait_for_samples(2 * _PROBE_SAMPLES)
            unloaded = probe.window(started, probe.mark(), label="hosts list, unloaded")

            with _request_flood(stack.base_url, "/v1/sessions", _FLOOD_CLIENTS) as completed:
                # Let the flood open its connections and fill the executor first.
                time.sleep(5)
                count_before = len(probe.samples())
                started = probe.mark()
                probe.wait_for_samples(count_before + _PROBE_SAMPLES, timeout_s=120)
                flooded = probe.window(started, probe.mark(), label="hosts list, flooded")

    # Kept in the log as before/after evidence.
    print(f"{unloaded.describe()}\n{flooded.describe()}\nflood requests: {completed[0]}")
    # Positive evidence that the flood ran and the delay applied.
    assert completed[0] > _FLOOD_CLIENTS, completed
    assert unloaded.quantile(0.5) >= _DATABASE_DELAY_S, unloaded.describe()
    assert not flooded.errors, flooded.describe()
    assert flooded.quantile(0.5) < 2 * unloaded.quantile(0.5), (
        f"{unloaded.describe()}\n{flooded.describe()}"
    )
