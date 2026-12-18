"""Fetch release bytes through an explicit egress Unix socket, with no direct path."""

from __future__ import annotations

import base64
import http.client
import io
import socket
import ssl
import time
from collections.abc import Buffer, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit


class DownloadError(ValueError):
    """The filtered transport did not return a usable HTTPS release."""


def _budget(sock: socket.socket, deadline: float, timeout: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Build-tool provisioning deadline exceeded")
    sock.settimeout(min(timeout, remaining))


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock: socket.socket, deadline: float, timeout: float) -> None:
        self.sock, self.deadline, self.timeout = sock, deadline, timeout
        self.stream = sock.makefile("rb", buffering=0)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer) -> int | None:
        _budget(self.sock, self.deadline, self.timeout)
        return self.stream.readinto(buffer)

    def close(self) -> None:
        self.stream.close()
        super().close()


@dataclass
class _Body:
    response: http.client.HTTPResponse

    def read(self, size: int = -1, /) -> bytes:
        # Short reads let the cache check its deadline during a trickling body.
        return self.response.read1(size)


class _Tunnel(http.client.HTTPSConnection):
    def __init__(
        self, host: str, port: int, source: FilteredReleaseSource, deadline: float
    ) -> None:
        # Avoid create_default_context's ambient SSLKEYLOGFILE support.
        self._tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._tls_context.load_verify_locations(cafile=str(source.ca_bundle))
        super().__init__(
            host,
            port,
            timeout=source.timeout,
            context=self._tls_context,
        )
        self._socket_path = str(source.socket_path)
        self._deadline = deadline
        self._idle_timeout = source.timeout

        class Response(http.client.HTTPResponse):
            def __init__(
                self, sock: socket.socket, debuglevel: int = 0, method: str | None = None
            ) -> None:
                super().__init__(sock, debuglevel=debuglevel, method=method)
                self.fp.close()
                self.fp = io.BufferedReader(_DeadlineReader(sock, deadline, source.timeout))

        self.response_class = Response
        token = base64.b64encode(f"omnigent:{source.auth_token}".encode()).decode()
        self.set_tunnel(host, port, {"Proxy-Authorization": f"Basic {token}"})

    def connect(self) -> None:
        # Never call HTTPSConnection.connect: that would open a direct TCP socket.
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock = sock
        try:
            _budget(sock, self._deadline, self._idle_timeout)
            sock.connect(self._socket_path)
            _budget(sock, self._deadline, self._idle_timeout)
            # The stdlib's CONNECT handshake is omitted from its public stubs.
            self._tunnel()  # type: ignore[missing-attribute]
            _budget(sock, self._deadline, self._idle_timeout)
            self.sock = self._tls_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            self.sock = None
            raise


@dataclass(frozen=True)
class FilteredReleaseSource:
    """Trusted runner inputs from its existing egress handle; never agent settings."""

    socket_path: Path
    ca_bundle: Path
    auth_token: str | None = field(default=None, repr=False)
    timeout: float = 60

    @contextmanager
    def open(self, url: str, *, deadline: float | None = None) -> Iterator[_Body]:
        if not self.auth_token:
            raise ValueError("Build-tool downloads require a nonempty auth token")
        if deadline is None:
            deadline = time.monotonic() + 600
        for _ in range(6):
            if any(ord(char) <= 32 or ord(char) == 127 for char in url):
                raise DownloadError("Invalid release URL")
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
            ):
                raise DownloadError(
                    "Release downloads and redirects must use HTTPS without credentials"
                )
            connection = _Tunnel(parsed.hostname, parsed.port or 443, self, deadline)
            try:
                connection.connect()
                assert connection.sock is not None
                _budget(connection.sock, deadline, self.timeout)
                target = parsed.path or "/"
                if parsed.query:
                    target += "?" + parsed.query
                connection.request("GET", target, headers={"Accept-Encoding": "identity"})
                with connection.getresponse() as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.getheader("Location")
                        if not location:
                            raise DownloadError("Release redirect has no location")
                        url = urljoin(url, location)
                        continue
                    if response.status != 200:
                        raise DownloadError(
                            f"Filtered release request returned HTTP {response.status}"
                        )
                    yield _Body(response)
                    return
            finally:
                connection.close()
        raise DownloadError("Release redirect limit exceeded")
