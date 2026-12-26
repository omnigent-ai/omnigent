"""Guard HTTPS releases and redirects against bypassing the existing authenticated L7 proxy."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import io
import socket
import ssl
import sys
import time
from pathlib import Path

import pytest

from omnigent.inner.egress.ca import ensure_ca
from omnigent.inner.egress.certs import HostCertCache
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.egress.rules import parse_rules
from omnigent.sandbox.build_tool_download import DownloadError, FilteredReleaseSource
from omnigent.sandbox.build_tools import CacheError, ToolFile, ToolRelease, prepare_tool_cache

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Build-tool transport targets Linux"
)


@pytest.mark.parametrize("framing", ["headers", "chunks"])
def test_provisioning_deadline_bounds_framing(
    framing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slow HTTP framing must not monopolize the cache lock beyond the absolute budget."""
    now = [0.0]
    response = (
        b"HTTP/1.1 200 OK\r\nX-Slow: " + b"x" * 70 + b"\r\nContent-Length: 1\r\n\r\np"
        if framing == "headers"
        else b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1;"
        + b"x" * 70
        + b"\r\np\r\n0\r\n\r\n"
    )

    class Origin:
        def __init__(self, *args: object) -> None:
            self.data = io.BytesIO(b"HTTP/1.0 200 OK\r\n\r\n")
            self.tls = False
            self.timeout = 60.0

        def settimeout(self, timeout: float) -> None:
            self.timeout = timeout

        def connect(self, path: str) -> None:
            pass

        def sendall(self, data: bytes) -> None:
            pass

        def recv_into(self, buffer: bytearray) -> int:
            if self.tls:
                now[0] += min(10, self.timeout)
                if self.timeout < 10:
                    raise TimeoutError("Origin exceeded its socket timeout")
            data = self.data.read(1)
            buffer[: len(data)] = data
            return len(data)

        def makefile(self, mode: str, buffering: int = -1) -> io.IOBase:
            raw = socket.SocketIO(self, mode)
            return raw if buffering == 0 else io.BufferedReader(raw)

        def _decref_socketios(self) -> None:
            pass

        def close(self) -> None:
            pass

    def handshake(context: ssl.SSLContext, origin: Origin, **kwargs: object) -> Origin:
        origin.tls = True
        origin.data = io.BytesIO(response)
        return origin

    cert, _ = ensure_ca(cache_dir=tmp_path)
    monkeypatch.setattr(socket, "socket", Origin)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", handshake)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    digest = hashlib.sha256(b"p").hexdigest()
    release = ToolRelease(
        "test", "https://origin.test/tool", 1, digest, (ToolFile("tool", None, 1, digest),)
    )
    root = tmp_path / "cache"
    with pytest.raises((TimeoutError, CacheError)):
        prepare_tool_cache(
            root,
            FilteredReleaseSource(tmp_path / "proxy", cert, "release-token"),
            write_paths=[],
            releases=(release,),
        )
    assert now[0] == 600
    import fcntl  # POSIX-only; a module-level import breaks collection on Windows

    with (root / ".lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert {entry.name for entry in root.iterdir()} == {".lock"}


# A real TLS origin and proxy prove policy enforcement even with NO_PROXY=*.
@pytest.mark.parametrize(
    "case",
    [
        "allowed",
        "blocked-redirect",
        "http-redirect",
        "loop",
        "bad-auth",
        "no-proxy",
        "oversized",
        "missing-auth",
        "empty-auth",
    ],
)
async def test_release_transport_policy(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if case in {"missing-auth", "empty-auth"}:

        def unexpected_io(*args: object, **kwargs: object) -> None:
            pytest.fail("Unauthenticated download attempted I/O")

        monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", unexpected_io)
        monkeypatch.setattr(socket, "socket", unexpected_io)
        source = FilteredReleaseSource(
            tmp_path / "missing.sock",
            tmp_path / "missing-ca",
            None if case == "missing-auth" else "",
        )
        with pytest.raises(ValueError, match="nonempty auth token"):
            with source.open("https://origin.example.test/tool"):
                pytest.fail("Unauthenticated download succeeded")
        return
    cert, key = ensure_ca(cache_dir=tmp_path)
    headers: list[bytes] = []

    async def origin(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            headers.append(header)
            path = header.split(b" ")[1]
            if path == b"/blocked-redirect":
                response = b"HTTP/1.1 302 Found\r\nLocation: https://blocked.example.test/tool\r\n"
            elif path == b"/http-redirect":
                response = b"HTTP/1.1 302 Found\r\nLocation: http://localhost/tool\r\n"
            elif path == b"/loop":
                response = b"HTTP/1.1 302 Found\r\nLocation: /loop\r\n"
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nConnection: close\r\n\r\npinned"
                )
                await writer.drain()
                return
            writer.write(response + b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(
        origin, "127.0.0.1", 0, ssl=HostCertCache(cert, key).get_ssl_context("localhost")
    )
    port = server.sockets[0].getsockname()[1]
    proxy = EgressProxy(
        parse_rules(["GET localhost/**"]),
        cert,
        key,
        upstream_ca_bundle=cert,
        block_private_destinations=False,
        auth_token="release-token",
    )
    path = tmp_path / "proxy.sock"
    await proxy.start_unix(path)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "untrusted-ca"))
    keylog = tmp_path / "ambient-keylog"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    source = FilteredReleaseSource(
        path if case != "no-proxy" else tmp_path / "missing.sock",
        cert,
        "wrong" if case == "bad-auth" else "release-token",
        timeout=3,
    )
    responses: list[http.client.HTTPResponse] = []
    getresponse = http.client.HTTPConnection.getresponse

    def observe_response(connection: http.client.HTTPConnection) -> http.client.HTTPResponse:
        response = getresponse(connection)
        responses.append(response)
        return response

    # Observe the real external HTTP response, retaining it to expose a leaked owner.
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", observe_response)

    def fetch() -> bytes:
        with source.open(f"https://localhost:{port}/{case}") as body:
            return b"".join(iter(lambda: body.read(1024), b""))

    try:
        if case == "oversized":
            digest = hashlib.sha256(b"p").hexdigest()
            release = ToolRelease(
                "test",
                f"https://localhost:{port}/oversized",
                1,
                digest,
                (ToolFile("tool", None, 1, digest),),
            )
            with pytest.raises(CacheError, match="exceeds its pinned length") as retained:
                await asyncio.to_thread(
                    prepare_tool_cache,
                    tmp_path / "cache",
                    source,
                    write_paths=[],
                    releases=(release,),
                )
            # Keep the consumer exception/traceback alive; EOF and GC must not close it for us.
            assert retained.value.__traceback__ is not None
            assert responses and all(response.closed for response in responses)
        elif case == "allowed":
            assert await asyncio.to_thread(fetch) == b"pinned"
        else:
            with pytest.raises((DownloadError, OSError)) as error:
                await asyncio.to_thread(fetch)
            if case == "blocked-redirect":
                assert "403" in str(error.value)
            if case == "bad-auth":
                assert "407" in str(error.value)
            if case == "http-redirect":
                assert "must use HTTPS" in str(error.value)
            if case == "loop":
                assert "redirect limit" in str(error.value)
        if case in {"allowed", "blocked-redirect", "http-redirect", "loop"}:
            assert headers
        assert all(b"Proxy-Authorization:" not in header for header in headers)
        assert not keylog.exists()
    finally:
        await proxy.stop()
        server.close()
        await server.wait_closed()
