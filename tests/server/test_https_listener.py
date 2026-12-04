"""Real loopback tests for the HTTPS/HTTP-2 listener beside uvicorn.

These bind loopback ports and speak TLS, because what matters is the browser's
view: ALPN must pick ``h2`` so many SSE streams share one connection, the app
must see uvicorn's lifespan state, and shutdown must not hang on open streams.
"""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from omnigent.host.local_https import ensure_local_certificate
from omnigent.server.graceful_shutdown import ShutdownSignalingServer
from omnigent.server.https_listener import HttpsListener

_STREAMS = 8


def _app() -> FastAPI:
    lifespan_events: list[str] = []

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, str]]:
        lifespan_events.append("startup")
        yield {"marker": "from-uvicorn-lifespan"}
        lifespan_events.append("shutdown")

    app = FastAPI(lifespan=lifespan)
    release = asyncio.Event()
    app.state.release = release
    app.state.lifespan_events = lifespan_events

    @app.get("/state")
    async def state(request: Request) -> dict[str, str]:
        return {"marker": request.state.marker}

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def events() -> AsyncIterator[bytes]:
            yield b"data: open\n\n"
            await release.wait()

        return StreamingResponse(events(), media_type="text/event-stream")

    return app


@dataclass
class _Serving:
    server: ShutdownSignalingServer
    task: asyncio.Task[None]
    https_port: int
    plain_port: int
    verify: ssl.SSLContext


@asynccontextmanager
async def _serving(tmp_path: Path, app: FastAPI) -> AsyncIterator[_Serving]:
    """Run uvicorn with the HTTPS listener beside it; always shut both down."""
    files = ensure_local_certificate(tmp_path / "tls")
    listener = HttpsListener(
        app,
        host="127.0.0.1",
        port=0,
        certfile=files.cert_path,
        keyfile=files.key_path,
        graceful_timeout=2,
    )
    server = ShutdownSignalingServer(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, lifespan="on"),
        https_listener=listener,
    )
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started
        yield _Serving(
            server=server,
            task=task,
            https_port=listener.port,
            plain_port=server.servers[0].sockets[0].getsockname()[1],
            verify=ssl.create_default_context(cafile=str(files.ca_cert_path)),
        )
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)
        listener.close()


async def test_https_listener_multiplexes_sse_streams_over_http2(tmp_path: Path) -> None:
    app = _app()
    async with _serving(tmp_path, app) as serving:
        async with httpx.AsyncClient(
            http2=True,
            trust_env=False,
            verify=serving.verify,
            base_url=f"https://127.0.0.1:{serving.https_port}",
            limits=httpx.Limits(max_connections=1),
        ) as client:
            state = await client.get("/state")
            assert state.http_version == "HTTP/2"
            assert state.json() == {"marker": "from-uvicorn-lifespan"}

            # More concurrent streams than HTTP/1.1's six-per-origin budget,
            # all open at once on the client's single connection.
            async with contextlib_nested(client, _STREAMS) as first_events:
                assert first_events == [b"data: open"] * _STREAMS
                assert (await client.get("/state")).status_code == 200
                app.state.release.set()

        # The plain listener keeps serving the same app for hosts and the CLI.
        async with httpx.AsyncClient(trust_env=False) as plain:
            response = await plain.get(f"http://127.0.0.1:{serving.plain_port}/state")
            assert response.json() == {"marker": "from-uvicorn-lifespan"}
    # Both listeners share one lifespan run.
    assert app.state.lifespan_events == ["startup", "shutdown"]


async def test_shutdown_completes_while_an_https_stream_is_open(tmp_path: Path) -> None:
    app = _app()
    async with _serving(tmp_path, app) as serving:
        async with httpx.AsyncClient(
            http2=True,
            trust_env=False,
            verify=serving.verify,
            base_url=f"https://127.0.0.1:{serving.https_port}",
        ) as client:
            async with client.stream("GET", "/stream") as response:
                assert response.http_version == "HTTP/2"
                first = await response.aiter_lines().__anext__()
                assert first == "data: open"
                serving.server.should_exit = True
                # The held stream must not keep the server alive past the
                # graceful window plus margin.
                await asyncio.wait_for(serving.task, 15)
        with pytest.raises(httpx.ConnectError):
            async with httpx.AsyncClient(
                http2=True, trust_env=False, verify=serving.verify
            ) as client:
                await client.get(f"https://127.0.0.1:{serving.https_port}/state")


@asynccontextmanager
async def contextlib_nested(client: httpx.AsyncClient, count: int) -> AsyncIterator[list[bytes]]:
    """Open *count* SSE streams concurrently and yield each one's first line."""
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        responses = [
            await stack.enter_async_context(client.stream("GET", "/stream")) for _ in range(count)
        ]
        assert {response.http_version for response in responses} == {"HTTP/2"}
        lines = [await response.aiter_lines().__anext__() for response in responses]
        yield [line.encode() for line in lines]


def test_listener_fails_before_startup_when_the_port_is_taken(tmp_path: Path) -> None:
    files = ensure_local_certificate(tmp_path / "tls")
    first = HttpsListener(
        _app(),
        host="127.0.0.1",
        port=0,
        certfile=files.cert_path,
        keyfile=files.key_path,
        graceful_timeout=1,
    )
    try:
        with pytest.raises(OSError):
            HttpsListener(
                _app(),
                host="127.0.0.1",
                port=first.port,
                certfile=files.cert_path,
                keyfile=files.key_path,
                graceful_timeout=1,
            )
    finally:
        first.close()


async def test_wait_stopped_propagates_the_callers_cancellation(tmp_path: Path) -> None:
    files = ensure_local_certificate(tmp_path / "tls")
    listener = HttpsListener(
        _app(),
        host="127.0.0.1",
        port=0,
        certfile=files.cert_path,
        keyfile=files.key_path,
        graceful_timeout=30,
    )
    try:
        serving = asyncio.create_task(asyncio.Event().wait())
        waiter = asyncio.create_task(listener.wait_stopped(serving))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await asyncio.sleep(0)
        assert serving.cancelled()

        # The awaited task's own cancellation is not the caller's and stays quiet.
        already_cancelled = asyncio.create_task(asyncio.Event().wait())
        await asyncio.sleep(0)
        already_cancelled.cancel()
        await listener.wait_stopped(already_cancelled)
    finally:
        listener.close()
