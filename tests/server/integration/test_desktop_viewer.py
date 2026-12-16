"""A desktop stream through a real server and an in-process host, no browser."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import websockets

from omnigent.host.connect import HostProcess
from omnigent.host.identity import HostIdentity
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from tests.server.integration.test_session_host_launch import _host_app
from tests.server.routes.test_terminal_attach import _served_on_loopback

pytestmark = pytest.mark.asyncio

_GREETING = b"RFB 003.008\n"


@contextlib.asynccontextmanager
async def _fake_vnc_server() -> AsyncIterator[str]:
    """A VNC stand-in that sends the RFB greeting, then echoes."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(_GREETING)
        await writer.drain()
        while data := await reader.read(4096):
            writer.write(data)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        host, port = server.sockets[0].getsockname()[:2]
        yield f"{host}:{port}"
    finally:
        server.close()
        await server.wait_closed()


async def test_rfb_bytes_cross_a_real_server_and_host_with_no_runner(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _host_app(
        db_uri,
        tmp_path,
        feature_flags=resolve_feature_flags({FEATURES_ENV_VAR: "desktop_viewer"}),
    )
    host_id = uuid.uuid4().hex
    async with _fake_vnc_server() as vnc_addr:
        monkeypatch.setenv("OMNIGENT_DESKTOP_VNC_ADDR", vnc_addr)
        with _served_on_loopback(app) as port:
            base = f"http://127.0.0.1:{port}"
            host = HostProcess(
                identity=HostIdentity(host_id=host_id, name="desktop-host"), server_url=base
            )
            monkeypatch.setattr(
                host, "_build_connect_headers", lambda: {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
            )
            monkeypatch.setattr(host, "_initialize_capabilities", AsyncMock())
            serving = asyncio.create_task(host._connect_and_serve())
            try:
                async with httpx.AsyncClient(base_url=base) as client:
                    detail: dict[str, object] = {}
                    async with asyncio.timeout(15):
                        while detail.get("desktop_viewer_supported") is not True:
                            await asyncio.sleep(0.05)
                            detail = (await client.get(f"/v1/hosts/{host_id}")).json()
                # The desktop belongs to the host: no runner is alive, and none is needed.
                assert detail["runners"] == []

                url = (
                    f"ws://127.0.0.1:{port}/v1/hosts/{host_id}/desktop/attach"
                    f"?omnigent_slice_key={host_id}"
                )
                async with websockets.connect(
                    url, origin=OMNIGENT_INTERNAL_WS_ORIGIN, open_timeout=10
                ) as viewer:
                    assert await asyncio.wait_for(viewer.recv(), 10) == _GREETING
                    await viewer.send(b"RFB 003.008\n")
                    assert await asyncio.wait_for(viewer.recv(), 10) == b"RFB 003.008\n"
            finally:
                serving.cancel()
                with contextlib.suppress(BaseException):
                    await serving
