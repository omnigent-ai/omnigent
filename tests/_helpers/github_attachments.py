"""github.com's attachment images for a child process, through a local HTTPS proxy.

The proxy terminates TLS for github.com and GitHub's user-asset bucket with a test CA. An
attachment URL redirects to its signed bucket URL, as github.com does, and the bucket answers
the image. Every request is recorded with whether it carried a token.
"""

from __future__ import annotations

import re
import struct
import threading
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omnigent.inner.egress.ca import ensure_ca
from omnigent.inner.egress.certs import HostCertCache

ATTACHMENT_HOST = "github.com"
BUCKET_HOST = "github-production-user-asset-6210df.s3.amazonaws.com"
_ASSET_ID = re.compile(r"[0-9a-f-]{1,64}")


def solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A PNG of one color, built with the standard library."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


# Big enough to see in a screenshot.
PNG = solid_png(240, 120, (79, 70, 229))


@dataclass
class GitHubAttachments:
    """The proxy's address, the environment a child needs to use it, and what it was asked."""

    proxy_url: str
    env: dict[str, str]
    # Each request as ``(host, path, carried a token)``.
    requests: list[tuple[str, str, bool]] = field(default_factory=list)


def attachment_url(asset: str) -> str:
    """The attachment URL github.com gives an uploaded image."""
    return f"https://{ATTACHMENT_HOST}/user-attachments/assets/{asset}"


@contextmanager
def github_attachments(directory: Path, image: bytes = PNG) -> Iterator[GitHubAttachments]:
    """Serve github.com's attachments, redirecting each to the bucket, which answers ``image``."""
    ca, key = ensure_ca(cache_dir=directory)
    certs = HostCertCache(ca, key)
    attachments = GitHubAttachments(proxy_url="", env={})

    class Upstream(BaseHTTPRequestHandler):
        """One request on a CONNECT tunnel, as github.com or the bucket answers it."""

        def do_GET(self) -> None:
            host = (self.headers.get("Host") or "").split(":", 1)[0]
            path = self.path.split("?", 1)[0]
            attachments.requests.append((host, path, "Authorization" in self.headers))
            prefix = "/user-attachments/assets/"
            asset = path[len(prefix) :] if path.startswith(prefix) else ""
            # Only an ID of hex digits and dashes goes into the redirect, as GitHub's are.
            if host == ATTACHMENT_HOST and _ASSET_ID.fullmatch(asset):
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"https://{BUCKET_HOST}/1/{asset}.png?X-Amz-Algorithm=AWS4-HMAC-SHA256"
                    "&X-Amz-Signature=example",
                )
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif host == BUCKET_HOST:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(image)))
                self.end_headers()
                self.wfile.write(image)
            else:
                self.send_error(404)

        def log_message(self, format: str, *args: object) -> None:
            pass

    class Proxy(BaseHTTPRequestHandler):
        """CONNECT to github.com or the bucket, with TLS ended here under the test CA."""

        def do_CONNECT(self) -> None:
            host = self.path.rsplit(":", 1)[0]
            if host not in {ATTACHMENT_HOST, BUCKET_HOST}:
                self.send_error(403)
                return
            self.send_response(200)
            self.end_headers()
            tunnel = certs.get_ssl_context(host).wrap_socket(self.connection, server_side=True)
            Upstream(tunnel, self.client_address, self.server)
            self.close_connection = True

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    attachments.proxy_url = f"http://127.0.0.1:{server.server_address[1]}"
    attachments.env = {
        "HTTPS_PROXY": attachments.proxy_url,
        "https_proxy": attachments.proxy_url,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "SSL_CERT_FILE": str(ca),
    }
    try:
        yield attachments
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
