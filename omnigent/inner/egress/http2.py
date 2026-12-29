"""HTTP/2 & gRPC L7 inspection tunnel for :class:`~omnigent.inner.egress.proxy.EgressProxy`.

Terminates inbound HTTP/2 over an established CONNECT MITM TLS tunnel using
``h2``, enforces authority binding, :mod:`~omnigent.inner.egress.rules`, and
credential rewriting on every stream, and relays allowed streams (including
bidirectional streaming frames, flow control, and gRPC trailers) to an
upstream HTTP/2 TLS connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import quote

from omnigent.inner.egress.grant_lifecycle import GrantAdmission, ProxyGrantLifecycle
from omnigent.inner.egress.rules import EgressRule, check_request, is_dns_safe_host

if TYPE_CHECKING:
    import h2.connection

logger = logging.getLogger(__name__)

HostPolicyCheck = Callable[[str, int], bool]


def host_policy_allows(check: HostPolicyCheck, host: str, port: int) -> bool:
    """Apply a trusted synchronous restriction, denying on failure or invalid results."""
    try:
        return check(host, port) is True
    except Exception:  # noqa: BLE001 — policy failures must deny without exposing details
        logger.warning("Host policy check failed for %s:%d", host, port)
        return False


_BUF_SIZE = 65536
_STREAM_RECV_WINDOW = 65535
_MAX_CONCURRENT_STREAMS = 32
_CONN_RECV_WINDOW = _STREAM_RECV_WINDOW * _MAX_CONCURRENT_STREAMS
_MAX_CONCURRENT_HTTP1_FALLBACK_STREAMS = _MAX_CONCURRENT_STREAMS
_ADMISSION_TIMEOUT_SECONDS = 30.0
_MIN_PRINTABLE_BYTE = 0x20
_DEL_BYTE = 0x7F
_HTTP_METHOD_TOKEN_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HTTP_HEADER_NAME_BYTES_RE = re.compile(rb"[!#$%&'*+.^_`|~0-9a-z-]+")


def _is_safe_header_value(value: bytes) -> bool:
    """Reject CR, LF, NUL, and non-HTAB control bytes in HTTP header values."""
    return all(b == 0x09 or (_MIN_PRINTABLE_BYTE <= b < _DEL_BYTE) or b >= 0x80 for b in value)


class _H1StreamAborted(Exception):
    """Internal signal that a fallback stream was cancelled or reset by the client."""


_HOP_BY_HOP_HEADERS = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authorization",
        b"proxy-connection",
        b"transfer-encoding",
        b"upgrade",
    }
)
_STATUS_REASONS = {
    400: "Bad Request",
    403: "Forbidden",
    502: "Bad Gateway",
    503: "Service Unavailable",
}
_GRPC_PERMISSION_DENIED = 7
_GRPC_UNAVAILABLE = 14


class H2RequestRejected(ValueError):
    """Inbound HTTP/2 request failed structural or authority validation."""

    def __init__(self, reason: str, *, is_grpc: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.is_grpc = is_grpc


@dataclass(frozen=True)
class ParsedH2Request:
    """Validated HTTP/2 request pseudo-headers and filtered regular headers."""

    method: str
    path: str
    authority: str
    scheme: str
    is_grpc: bool
    regular_headers: tuple[tuple[bytes, bytes], ...]


@dataclass
class _OutboundStreamState:
    """Buffered data, flow-control acks, and trailers for one stream direction."""

    pending_data: bytearray = field(default_factory=bytearray)
    pending_ack: int = 0
    pending_trailers: list[tuple[bytes, bytes]] | None = None
    end_stream_pending: bool = False
    ended: bool = False


def _to_bytes(value: bytes | str) -> bytes:
    if isinstance(value, bytes):
        return value
    return value.encode("latin-1")


def _is_grpc_content_type(value: bytes) -> bool:
    """Return whether a ``content-type`` header value is gRPC per PROTOCOL-HTTP2."""
    lowered = value.strip().lower()
    return lowered == b"application/grpc" or lowered.startswith(
        (b"application/grpc+", b"application/grpc;")
    )


def _decode_safe_ascii(raw: bytes) -> str | None:
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if any(ord(ch) < _MIN_PRINTABLE_BYTE or ord(ch) >= _DEL_BYTE for ch in text):
        return None
    return text


def parse_h2_authority(authority: str) -> tuple[str, int | None]:
    """Parse an HTTP/2 ``:authority`` or ``host`` header into ``(host, port)``.

    Rejects userinfo (``@``), path/query delimiters, control bytes, non-DNS
    hosts, and invalid ports.

    :param authority: Header value such as ``"cache.internal.example.com:444"``.
    :returns: ``(lower_host, optional_port)``.
    :raises ValueError: On malformed or unsafe authority values.
    """
    if not authority or any(
        ord(ch) < _MIN_PRINTABLE_BYTE or ord(ch) >= _DEL_BYTE for ch in authority
    ):
        raise ValueError("authority contains forbidden characters")
    if any(ch in authority for ch in ("@", "/", "?", "#", " ", "\t")):
        raise ValueError("authority contains forbidden delimiter")
    port: int | None = None
    if ":" in authority:
        host_part, port_str = authority.split(":", 1)
        if not port_str or not port_str.isascii() or not port_str.isdigit():
            raise ValueError("authority contains invalid port")
        port = int(port_str)
        if not 1 <= port <= 65535:
            raise ValueError("authority port out of range")
    else:
        host_part = authority
    host = host_part.lower()
    if not is_dns_safe_host(host):
        raise ValueError("authority host contains forbidden characters")
    return host, port


def validate_h2_request_headers(
    raw_headers: Iterable[tuple[bytes | str, bytes | str]],
    *,
    connect_host: str,
    connect_port: int,
) -> ParsedH2Request:
    """Validate HTTP/2 request headers and enforce CONNECT authority binding.

    :param raw_headers: Decoded header pairs from ``h2`` ``RequestReceived``.
    :param connect_host: Target hostname from the outer ``CONNECT`` request.
    :param connect_port: Target port from the outer ``CONNECT`` request.
    :returns: A :class:`ParsedH2Request` ready for policy and credential checks.
    :raises H2RequestRejected: If required pseudo-headers are missing/malformed
        or ``:authority`` / ``host`` does not match the CONNECT target.
    """
    pseudo: dict[bytes, bytes] = {}
    host_headers: list[bytes] = []
    content_types: list[bytes] = []
    regular: list[tuple[bytes, bytes]] = []

    for raw_name, raw_value in raw_headers:
        name = _to_bytes(raw_name).lower()
        value = _to_bytes(raw_value)
        if name == b"content-type":
            content_types.append(value)
        if name.startswith(b":"):
            if name in pseudo:
                is_grpc = bool(content_types) and all(
                    _is_grpc_content_type(v) for v in content_types
                )
                raise H2RequestRejected(
                    f"duplicate pseudo-header {name.decode('latin-1')!r}",
                    is_grpc=is_grpc,
                )
            pseudo[name] = value
            continue
        if name in _HOP_BY_HOP_HEADERS:
            continue
        if not _HTTP_HEADER_NAME_BYTES_RE.fullmatch(name) or not _is_safe_header_value(value):
            is_grpc = bool(content_types) and all(_is_grpc_content_type(v) for v in content_types)
            raise H2RequestRejected("malformed HTTP/2 header name or value", is_grpc=is_grpc)
        if name == b"host":
            host_headers.append(value)
            continue
        regular.append((name, value))

    # Require every content-type header to be gRPC so duplicate headers cannot
    # smuggle a non-gRPC payload through a gRPC-only egress rule.
    is_grpc = bool(content_types) and all(_is_grpc_content_type(v) for v in content_types)

    raw_method = pseudo.get(b":method")
    raw_path = pseudo.get(b":path")
    if raw_method is None or raw_path is None:
        raise H2RequestRejected("missing required :method or :path pseudo-header", is_grpc=is_grpc)

    method = _decode_safe_ascii(raw_method)
    path = _decode_safe_ascii(raw_path)
    if not method or not path:
        raise H2RequestRejected("malformed :method or :path pseudo-header", is_grpc=is_grpc)
    if not _HTTP_METHOD_TOKEN_RE.fullmatch(method):
        raise H2RequestRejected("malformed :method pseudo-header", is_grpc=is_grpc)
    if " " in path:
        raise H2RequestRejected("malformed :path pseudo-header", is_grpc=is_grpc)
    method = method.upper()
    if not path.startswith("/") and not (method == "OPTIONS" and path == "*"):
        raise H2RequestRejected("invalid HTTP/2 :path pseudo-header", is_grpc=is_grpc)

    if len(host_headers) > 1:
        raise H2RequestRejected("multiple host headers are not allowed", is_grpc=is_grpc)

    raw_authority = pseudo.get(b":authority")
    raw_host_hdr = host_headers[0] if host_headers else None
    if raw_authority is None and raw_host_hdr is None:
        raise H2RequestRejected("missing :authority header", is_grpc=is_grpc)

    expected_host = connect_host.lower()
    parsed_authority: tuple[str, int | None] | None = None
    if raw_authority is not None:
        authority_str = _decode_safe_ascii(raw_authority)
        if authority_str is None:
            raise H2RequestRejected("malformed :authority header", is_grpc=is_grpc)
        try:
            parsed_authority = parse_h2_authority(authority_str)
        except ValueError as exc:
            raise H2RequestRejected(str(exc), is_grpc=is_grpc) from None
        auth_host, auth_port = parsed_authority
        if auth_host != expected_host:
            raise H2RequestRejected(
                f":authority host {auth_host!r} does not match CONNECT target {expected_host!r}",
                is_grpc=is_grpc,
            )
        if auth_port is not None and auth_port != connect_port:
            raise H2RequestRejected(
                f":authority port {auth_port} does not match CONNECT port {connect_port}",
                is_grpc=is_grpc,
            )

    if raw_host_hdr is not None:
        host_hdr_str = _decode_safe_ascii(raw_host_hdr)
        if host_hdr_str is None:
            raise H2RequestRejected("malformed host header", is_grpc=is_grpc)
        try:
            hdr_host, hdr_port = parse_h2_authority(host_hdr_str)
        except ValueError as exc:
            raise H2RequestRejected(str(exc), is_grpc=is_grpc) from None
        if hdr_host != expected_host:
            raise H2RequestRejected(
                f"host header {hdr_host!r} does not match CONNECT target {expected_host!r}",
                is_grpc=is_grpc,
            )
        if hdr_port is not None and hdr_port != connect_port:
            raise H2RequestRejected(
                f"host header port {hdr_port} does not match CONNECT port {connect_port}",
                is_grpc=is_grpc,
            )
        if parsed_authority is not None and hdr_port is not None:
            _, auth_port = parsed_authority
            if auth_port is not None and auth_port != hdr_port:
                raise H2RequestRejected(
                    ":authority and host header ports differ",
                    is_grpc=is_grpc,
                )

    canonical_authority = (
        f"{expected_host}:{connect_port}" if connect_port != 443 else expected_host
    )
    scheme_raw = pseudo.get(b":scheme", b"https")
    scheme = _decode_safe_ascii(scheme_raw)
    if scheme is None or scheme.lower() != "https":
        raise H2RequestRejected(f"unsupported HTTP/2 :scheme {scheme_raw!r}", is_grpc=is_grpc)

    return ParsedH2Request(
        method=method,
        path=path,
        authority=canonical_authority,
        scheme="https",
        is_grpc=is_grpc,
        regular_headers=tuple(regular),
    )


def build_h2_error_response(
    status: int,
    message: str,
    *,
    is_grpc: bool,
) -> tuple[list[tuple[bytes, bytes]], bytes | None]:
    """Build an HTTP/2 error response (Trailers-Only gRPC status when gRPC)."""
    status_bytes = str(status).encode("ascii")
    if is_grpc:
        code = _GRPC_PERMISSION_DENIED if status == 403 else _GRPC_UNAVAILABLE
        encoded_msg = quote(message, safe=" ").encode("ascii")
        headers = [
            (b":status", status_bytes),
            (b"content-type", b"application/grpc"),
            (b"grpc-status", str(code).encode("ascii")),
            (b"grpc-message", encoded_msg),
        ]
        return headers, None
    reason = _STATUS_REASONS.get(status, "Error")
    body = f"{status} {reason}: {message}\r\n".encode()
    headers = [
        (b":status", status_bytes),
        (b"content-type", b"text/plain"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    return headers, body


def build_upstream_h2_headers(
    request: ParsedH2Request,
    *,
    regular_headers: Iterable[tuple[bytes, bytes]] | None = None,
) -> list[tuple[bytes, bytes]]:
    """Assemble outbound HTTP/2 headers with pseudo-headers first."""
    headers: list[tuple[bytes, bytes]] = [
        (b":method", request.method.encode("ascii")),
        (b":scheme", request.scheme.encode("ascii")),
        (b":authority", request.authority.encode("ascii")),
        (b":path", request.path.encode("ascii")),
    ]
    headers.extend(request.regular_headers if regular_headers is None else regular_headers)
    return headers


def _parse_single_content_length(
    headers: Iterable[tuple[bytes, bytes]],
) -> tuple[int | None, bool]:
    """Return ``(content_length, valid)`` from regular HTTP/2 headers."""
    values: set[int] = set()
    for name, value in headers:
        if name != b"content-length":
            continue
        stripped = value.strip()
        if not stripped or not stripped.isdigit():
            return None, False
        values.add(int(stripped))
    if not values:
        return None, True
    if len(values) > 1:
        return None, False
    return next(iter(values)), True


_FORBIDDEN_H1_TRAILER_NAMES = _HOP_BY_HOP_HEADERS | frozenset(
    {b"te", b"host", b"content-length", b"trailer", b"authorization"}
)


def _filter_h1_trailers(
    raw_headers: Iterable[tuple[bytes | str, bytes | str]],
) -> list[tuple[bytes, bytes]]:
    """Keep valid, RFC 9110-permitted trailer fields for HTTP/1.1 <-> HTTP/2 translation."""
    trailers: list[tuple[bytes, bytes]] = []
    for raw_name, raw_value in raw_headers:
        name = _to_bytes(raw_name).lower()
        value = _to_bytes(raw_value)
        if name.startswith(b":") or name in _FORBIDDEN_H1_TRAILER_NAMES:
            continue
        if not _HTTP_HEADER_NAME_BYTES_RE.fullmatch(name) or not _is_safe_header_value(value):
            raise ValueError("malformed HTTP trailer header")
        trailers.append((name, value))
    return trailers


@dataclass
class _Http1FallbackStream:
    """Inbound HTTP/2 stream streaming to an HTTP/1.1-only upstream."""

    request: ParsedH2Request
    regular_headers: list[tuple[bytes, bytes]]
    content_length: int | None = None
    ended_on_headers: bool = False
    use_chunked_req: bool = False
    body_queue: asyncio.Queue[tuple[bytes, int] | None] = field(default_factory=asyncio.Queue)
    pending_trailers: list[tuple[bytes, bytes]] | None = None
    trailers_rejected: bool = False
    pending_ack: int = 0
    prefetched_upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None


@dataclass
class _AdmittingStream:
    """Client stream awaiting async auth rewrite and upstream admission."""

    ended_on_headers: bool = False
    stream_ended: bool = False
    pending_data: list[tuple[bytes, int]] = field(default_factory=list)
    pending_trailers: list[tuple[bytes, bytes]] | None = None
    pending_ack: int = 0
    cancelled: bool = False
    task: asyncio.Task[None] | None = None


_H2_FRAME_HEADER_LEN = 9
_H2_FRAME_TYPE_GOAWAY = 0x07


def _extract_complete_h2_frames(buf: bytearray) -> list[bytes]:
    """Pop all complete 9-byte-framed HTTP/2 frames from *buf*."""
    frames: list[bytes] = []
    offset = 0
    total = len(buf)
    while total - offset >= _H2_FRAME_HEADER_LEN:
        payload_len = (buf[offset] << 16) | (buf[offset + 1] << 8) | buf[offset + 2]
        end = offset + _H2_FRAME_HEADER_LEN + payload_len
        if end > total:
            break
        frames.append(bytes(buf[offset:end]))
        offset = end
    if offset:
        del buf[:offset]
    return frames


@dataclass(eq=False)
class _UpstreamH2Conn:
    """State for one upstream HTTP/2 connection (active or gracefully draining)."""

    h2_conn: h2.connection.H2Connection
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    client_to_up: dict[int, int] = field(default_factory=dict)
    up_to_client: dict[int, int] = field(default_factory=dict)
    c2u_states: dict[int, _OutboundStreamState] = field(default_factory=dict)
    draining: bool = False
    task: asyncio.Task[None] | None = None
    grant_admission: GrantAdmission | None = None

    async def flush(self) -> None:
        async with self.write_lock:
            pending = self.h2_conn.data_to_send()
            if pending:
                self.writer.write(pending)
                await self.writer.drain()


@dataclass
class _Http1Head:
    """Parsed HTTP/1.1 response status line and headers."""

    status_bytes: bytes
    status_code: int
    headers: list[tuple[bytes, bytes]]
    content_length: int | None
    chunked: bool


async def _read_http1_head(
    reader: asyncio.StreamReader, *, timeout: float | None = 30
) -> _Http1Head:
    """Read one HTTP/1.1 response status line and header block."""
    status_line = (
        await reader.readline()
        if timeout is None
        else await asyncio.wait_for(reader.readline(), timeout=timeout)
    )
    if not status_line:
        raise OSError("upstream closed without HTTP/1.1 status line")
    parts = status_line.decode("latin-1", errors="replace").strip().split(" ", 2)
    if len(parts) < 2 or len(parts[1]) != 3 or not parts[1].isdigit():
        raise OSError("upstream returned malformed HTTP/1.1 status line")
    status_bytes = parts[1].encode("ascii")
    status_code = int(parts[1])

    raw_headers: list[tuple[bytes, bytes]] = []
    content_length: int | None = None
    chunked = False
    while True:
        line = await asyncio.wait_for(reader.readline(), timeout=30)
        if not line or line in (b"\r\n", b"\n"):
            break
        name_raw, sep, val_raw = line.partition(b":")
        if not sep:
            continue
        name = name_raw.strip().lower()
        value = val_raw.strip()
        if name == b"content-length" and value.isdigit():
            content_length = int(value)
        elif name == b"transfer-encoding" and b"chunked" in value.lower():
            chunked = True
        if name in _HOP_BY_HOP_HEADERS or name == b"te":
            continue
        if not _HTTP_HEADER_NAME_BYTES_RE.fullmatch(name) or not _is_safe_header_value(value):
            raise OSError("upstream returned malformed HTTP/1.1 header")
        raw_headers.append((name, value))

    if chunked:
        raw_headers = [(k, v) for k, v in raw_headers if k != b"content-length"]
    return _Http1Head(
        status_bytes=status_bytes,
        status_code=status_code,
        headers=raw_headers,
        content_length=None if chunked else content_length,
        chunked=chunked,
    )


def _filter_h2_headers(
    raw_headers: Iterable[tuple[bytes | str, bytes | str]],
) -> list[tuple[bytes, bytes]]:
    """Normalize header pairs to bytes and strip HTTP/1.1 hop-by-hop headers."""
    filtered: list[tuple[bytes, bytes]] = []
    for raw_name, raw_value in raw_headers:
        name = _to_bytes(raw_name).lower()
        if name in _HOP_BY_HOP_HEADERS:
            continue
        filtered.append((name, _to_bytes(raw_value)))
    return filtered


AuthHeaderRewriter = Callable[
    [str, str, tuple[tuple[bytes, bytes], ...]],
    Awaitable[tuple[list[tuple[bytes, bytes]], str | None, int]],
]
UpstreamOpener = Callable[
    [GrantAdmission | None],
    Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]],
]


async def forward_http2_tunnel(
    *,
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    host: str,
    port: int,
    initial_data: bytes,
    rules: list[EgressRule],
    open_upstream: UpstreamOpener,
    open_http1_upstream: UpstreamOpener | None = None,
    rewrite_auth: AuthHeaderRewriter,
    host_policy_check: HostPolicyCheck | None = None,
    grant_lifecycle: ProxyGrantLifecycle | None = None,
    optional_rules: list[EgressRule] | None = None,
    grant_transport_used: Callable[[GrantAdmission, asyncio.StreamWriter], None] | None = None,
) -> None:
    """Terminate inbound HTTP/2, enforce L7 rules per stream, and relay upstream."""
    import h2.config
    import h2.connection
    import h2.errors
    import h2.events
    import h2.exceptions
    import h2.settings

    client_h2 = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False, header_encoding=None)
    )
    client_h2.initiate_connection()
    client_h2.update_settings(
        {h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: _MAX_CONCURRENT_STREAMS}
    )
    client_h2.increment_flow_control_window(
        _CONN_RECV_WINDOW - _STREAM_RECV_WINDOW, stream_id=None
    )

    client_write_lock = asyncio.Lock()
    upstream_connect_lock = asyncio.Lock()

    active_upstream: _UpstreamH2Conn | None = None
    draining_upstreams: set[_UpstreamH2Conn] = set()
    upstream_is_http1 = False

    client_stream_conn: dict[int, _UpstreamH2Conn] = {}
    admitting_streams: dict[int, _AdmittingStream] = {}
    denied_client_streams: set[int] = set()
    u2c_states: dict[int, _OutboundStreamState] = {}
    h1_window_events: dict[int, asyncio.Event] = {}
    h1_fallback_streams: dict[int, _Http1FallbackStream] = {}
    h1_tasks: dict[int, asyncio.Task[None]] = {}
    grant_admissions: dict[int, GrantAdmission] = {}

    def _release_grant(stream_id: int) -> None:
        admission = grant_admissions.pop(stream_id, None)
        if admission is not None:
            admission.close()

    def _require_grant(stream_id: int) -> GrantAdmission | None:
        admission = grant_admissions.get(stream_id)
        if admission is not None:
            admission.require_active()
        return admission

    async def flush_client() -> None:
        async with client_write_lock:
            pending = client_h2.data_to_send()
            if pending:
                client_writer.write(pending)
                await client_writer.drain()

    async def flush_all_upstreams() -> None:
        conns: list[_UpstreamH2Conn] = list(draining_upstreams)
        if active_upstream is not None:
            conns.append(active_upstream)
        for conn in conns:
            await conn.flush()

    def _safe_reset(conn: h2.connection.H2Connection, stream_id: int, error_code: int) -> None:
        with contextlib.suppress(h2.exceptions.H2Error):
            conn.reset_stream(stream_id, error_code=error_code)

    def _safe_ack(conn: h2.connection.H2Connection | None, size: int, stream_id: int) -> None:
        if conn is None or size <= 0:
            return
        with contextlib.suppress(h2.exceptions.H2Error, ValueError):
            conn.acknowledge_received_data(size, stream_id)

    def _detach_stream_from_upstream(
        conn: _UpstreamH2Conn,
        client_stream_id: int,
        up_stream_id: int,
        *,
        drop_response: bool = False,
    ) -> None:
        conn.client_to_up.pop(client_stream_id, None)
        conn.up_to_client.pop(up_stream_id, None)
        dropped_c2u = conn.c2u_states.pop(up_stream_id, None)
        if dropped_c2u is not None and dropped_c2u.pending_ack > 0:
            _safe_ack(client_h2, dropped_c2u.pending_ack, client_stream_id)
            dropped_c2u.pending_ack = 0
        if client_stream_conn.get(client_stream_id) is conn:
            client_stream_conn.pop(client_stream_id, None)
        u2c = (
            u2c_states.pop(client_stream_id, None)
            if drop_response
            else u2c_states.get(client_stream_id)
        )
        if u2c is not None and u2c.pending_ack > 0:
            _safe_ack(conn.h2_conn, u2c.pending_ack, up_stream_id)
            u2c.pending_ack = 0
        if conn.draining and not conn.up_to_client:
            if conn.grant_admission is None:
                draining_upstreams.discard(conn)
            if (
                conn.task is not None
                and not conn.task.done()
                and conn.task is not asyncio.current_task()
            ):
                conn.task.cancel()

    def _cleanup_stream_pair(
        conn: _UpstreamH2Conn, client_stream_id: int, up_stream_id: int
    ) -> None:
        _detach_stream_from_upstream(conn, client_stream_id, up_stream_id, drop_response=True)
        _release_grant(client_stream_id)

    def _maybe_cleanup(conn: _UpstreamH2Conn, client_stream_id: int, up_stream_id: int) -> None:
        c2u = conn.c2u_states.get(up_stream_id)
        u2c = u2c_states.get(client_stream_id)
        if c2u is not None and c2u.ended and u2c is not None and u2c.ended:
            _cleanup_stream_pair(conn, client_stream_id, up_stream_id)

    def _flush_outbound_stream(
        target_h2: h2.connection.H2Connection,
        target_stream_id: int,
        state: _OutboundStreamState,
        *,
        ack_h2: h2.connection.H2Connection | None,
        ack_stream_id: int,
    ) -> None:
        while state.pending_data:
            try:
                window = target_h2.local_flow_control_window(target_stream_id)
            except h2.exceptions.H2Error:
                state.pending_data.clear()
                if state.pending_ack > 0:
                    _safe_ack(ack_h2, state.pending_ack, ack_stream_id)
                    state.pending_ack = 0
                return
            if window <= 0:
                return
            max_frame = max(1, target_h2.max_outbound_frame_size)
            chunk_size = min(len(state.pending_data), window, max_frame)
            chunk = bytes(state.pending_data[:chunk_size])
            del state.pending_data[:chunk_size]
            end_now = (
                not state.pending_data
                and state.end_stream_pending
                and state.pending_trailers is None
            )
            try:
                target_h2.send_data(target_stream_id, chunk, end_stream=end_now)
            except h2.exceptions.H2Error:
                state.pending_data.clear()
                if state.pending_ack > 0:
                    _safe_ack(ack_h2, state.pending_ack, ack_stream_id)
                    state.pending_ack = 0
                return
            if end_now:
                state.ended = True
                state.end_stream_pending = False
            if not state.pending_data and state.pending_ack > 0:
                _safe_ack(ack_h2, state.pending_ack, ack_stream_id)
                state.pending_ack = 0
            elif state.pending_ack > 0:
                ack_now = min(chunk_size, state.pending_ack)
                _safe_ack(ack_h2, ack_now, ack_stream_id)
                state.pending_ack -= ack_now

        if state.pending_ack > 0 and not state.pending_data:
            _safe_ack(ack_h2, state.pending_ack, ack_stream_id)
            state.pending_ack = 0

        if not state.pending_data and not state.ended:
            if state.pending_trailers is not None:
                trailers = state.pending_trailers
                state.pending_trailers = None
                state.end_stream_pending = False
                state.ended = True
                with contextlib.suppress(h2.exceptions.H2Error):
                    target_h2.send_headers(target_stream_id, trailers, end_stream=True)
            elif state.end_stream_pending:
                state.end_stream_pending = False
                state.ended = True
                with contextlib.suppress(h2.exceptions.H2Error):
                    target_h2.end_stream(target_stream_id)

    async def _send_client_error(
        stream_id: int,
        status: int,
        message: str,
        *,
        is_grpc: bool,
    ) -> None:
        _release_grant(stream_id)
        headers, body = build_h2_error_response(status, message, is_grpc=is_grpc)
        try:
            client_h2.send_headers(stream_id, headers, end_stream=body is None)
        except h2.exceptions.H2Error:
            await flush_client()
            return
        if body is not None:
            state = _OutboundStreamState(
                pending_data=bytearray(body),
                end_stream_pending=True,
            )
            u2c_states[stream_id] = state
            _flush_outbound_stream(client_h2, stream_id, state, ack_h2=None, ack_stream_id=0)
            if state.ended:
                u2c_states.pop(stream_id, None)
        await flush_client()

    async def _upstream_read_loop(conn: _UpstreamH2Conn) -> None:
        nonlocal active_upstream
        up_h2 = conn.h2_conn
        frame_buf = bytearray()

        def _retire_upstream(last_sid: int | None, error_code: int | None) -> bool:
            nonlocal active_upstream
            conn.draining = True
            if active_upstream is conn:
                active_upstream = None
                draining_upstreams.add(conn)
            for up_sid, client_sid in list(conn.up_to_client.items()):
                if last_sid is None or up_sid > last_sid:
                    _safe_reset(client_h2, client_sid, h2.errors.ErrorCodes.REFUSED_STREAM)
                    _cleanup_stream_pair(conn, client_sid, up_sid)
            return error_code != h2.errors.ErrorCodes.NO_ERROR or not conn.up_to_client

        try:
            while True:
                data = await conn.reader.read(_BUF_SIZE)
                if not data:
                    break
                frame_buf.extend(data)
                frames = _extract_complete_h2_frames(frame_buf)
                if not frames:
                    continue

                hard_terminate = False
                for frame in frames:
                    # Intercept graceful GOAWAY(NO_ERROR) before feeding h2: python-hyper/h2
                    # transitions to CLOSED immediately on GOAWAY and rejects subsequent
                    # response frames for already-accepted streams (<= last_stream_id).
                    if (
                        frame[3] == _H2_FRAME_TYPE_GOAWAY
                        and len(frame) >= _H2_FRAME_HEADER_LEN + 8
                    ):
                        last_sid = int.from_bytes(frame[9:13], "big") & 0x7FFFFFFF
                        error_code = int.from_bytes(frame[13:17], "big")
                        if error_code == h2.errors.ErrorCodes.NO_ERROR:
                            if _retire_upstream(last_sid, error_code):
                                hard_terminate = True
                            continue
                    try:
                        events = up_h2.receive_data(frame)
                    except h2.exceptions.ProtocolError as exc:
                        logger.warning(
                            "Upstream HTTP/2 protocol error for %s:%d - %s", host, port, exc
                        )
                        hard_terminate = True
                        break

                    for event in events:
                        if isinstance(event, h2.events.InformationalResponseReceived):
                            client_sid = conn.up_to_client.get(event.stream_id)
                            if client_sid is not None:
                                with contextlib.suppress(h2.exceptions.H2Error):
                                    client_h2.send_headers(
                                        client_sid,
                                        _filter_h2_headers(event.headers),
                                        end_stream=False,
                                    )
                        elif isinstance(event, h2.events.ResponseReceived):
                            client_sid = conn.up_to_client.get(event.stream_id)
                            if client_sid is not None:
                                u2c = u2c_states.get(client_sid)
                                end_stream = event.stream_ended is not None
                                with contextlib.suppress(h2.exceptions.H2Error):
                                    client_h2.send_headers(
                                        client_sid,
                                        _filter_h2_headers(event.headers),
                                        end_stream=end_stream,
                                    )
                                if end_stream and u2c is not None:
                                    u2c.ended = True
                                    _maybe_cleanup(conn, client_sid, event.stream_id)
                        elif isinstance(event, h2.events.DataReceived):
                            client_sid = conn.up_to_client.get(event.stream_id)
                            if client_sid is None:
                                _safe_ack(up_h2, event.flow_controlled_length, event.stream_id)
                            else:
                                u2c = u2c_states[client_sid]
                                if event.data:
                                    u2c.pending_data.extend(event.data)
                                u2c.pending_ack += event.flow_controlled_length
                                _flush_outbound_stream(
                                    client_h2,
                                    client_sid,
                                    u2c,
                                    ack_h2=up_h2,
                                    ack_stream_id=event.stream_id,
                                )
                        elif isinstance(event, h2.events.TrailersReceived):
                            client_sid = conn.up_to_client.get(event.stream_id)
                            if client_sid is not None:
                                u2c = u2c_states[client_sid]
                                u2c.pending_trailers = _filter_h2_headers(event.headers)
                                u2c.end_stream_pending = True
                                _flush_outbound_stream(
                                    client_h2,
                                    client_sid,
                                    u2c,
                                    ack_h2=up_h2,
                                    ack_stream_id=event.stream_id,
                                )
                                _maybe_cleanup(conn, client_sid, event.stream_id)
                        elif isinstance(event, h2.events.StreamEnded):
                            client_sid = conn.up_to_client.get(event.stream_id)
                            if client_sid is not None:
                                u2c = u2c_states.get(client_sid)
                                if u2c is not None and not u2c.ended:
                                    u2c.end_stream_pending = True
                                    _flush_outbound_stream(
                                        client_h2,
                                        client_sid,
                                        u2c,
                                        ack_h2=up_h2,
                                        ack_stream_id=event.stream_id,
                                    )
                                _maybe_cleanup(conn, client_sid, event.stream_id)
                        elif isinstance(event, h2.events.WindowUpdated):
                            if event.stream_id == 0:
                                for up_sid, state in list(conn.c2u_states.items()):
                                    client_sid = conn.up_to_client.get(up_sid)
                                    if client_sid is not None:
                                        _flush_outbound_stream(
                                            up_h2,
                                            up_sid,
                                            state,
                                            ack_h2=client_h2,
                                            ack_stream_id=client_sid,
                                        )
                                        _maybe_cleanup(conn, client_sid, up_sid)
                            else:
                                state = conn.c2u_states.get(event.stream_id)
                                client_sid = conn.up_to_client.get(event.stream_id)
                                if state is not None and client_sid is not None:
                                    _flush_outbound_stream(
                                        up_h2,
                                        event.stream_id,
                                        state,
                                        ack_h2=client_h2,
                                        ack_stream_id=client_sid,
                                    )
                                    _maybe_cleanup(conn, client_sid, event.stream_id)
                        elif isinstance(event, h2.events.RemoteSettingsChanged):
                            if (
                                h2.settings.SettingCodes.INITIAL_WINDOW_SIZE
                                in event.changed_settings
                            ):
                                for up_sid, state in list(conn.c2u_states.items()):
                                    client_sid = conn.up_to_client.get(up_sid)
                                    if client_sid is not None:
                                        _flush_outbound_stream(
                                            up_h2,
                                            up_sid,
                                            state,
                                            ack_h2=client_h2,
                                            ack_stream_id=client_sid,
                                        )
                                        _maybe_cleanup(conn, client_sid, up_sid)
                        elif isinstance(event, h2.events.StreamReset):
                            client_sid = conn.up_to_client.get(event.stream_id)
                            if client_sid is not None:
                                u2c = u2c_states.get(client_sid)
                                if (
                                    event.error_code == h2.errors.ErrorCodes.NO_ERROR
                                    and u2c is not None
                                    and (u2c.ended or u2c.end_stream_pending)
                                ):
                                    _detach_stream_from_upstream(conn, client_sid, event.stream_id)
                                    if u2c.ended:
                                        u2c_states.pop(client_sid, None)
                                        _release_grant(client_sid)
                                else:
                                    _safe_reset(client_h2, client_sid, event.error_code)
                                    _cleanup_stream_pair(conn, client_sid, event.stream_id)
                        elif isinstance(event, h2.events.ConnectionTerminated):
                            if _retire_upstream(event.last_stream_id, event.error_code):
                                hard_terminate = True

                await flush_client()
                await conn.flush()
                if hard_terminate or (conn.draining and not conn.up_to_client):
                    break
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception:
            logger.exception("Unexpected error reading HTTP/2 upstream %s:%d", host, port)
        finally:
            if active_upstream is conn:
                active_upstream = None
            if conn.grant_admission is None:
                draining_upstreams.discard(conn)
            for up_sid, client_sid in list(conn.up_to_client.items()):
                u2c = u2c_states.get(client_sid)
                if u2c is not None and (u2c.ended or u2c.end_stream_pending):
                    # Preserve already-completed upstream responses (data + trailers)
                    # while they finish draining under downstream flow control.
                    _detach_stream_from_upstream(conn, client_sid, up_sid)
                    if u2c.ended:
                        u2c_states.pop(client_sid, None)
                        _release_grant(client_sid)
                else:
                    _safe_reset(client_h2, client_sid, h2.errors.ErrorCodes.INTERNAL_ERROR)
                    _cleanup_stream_pair(conn, client_sid, up_sid)
            with contextlib.suppress(Exception):
                await flush_client()
            with contextlib.suppress(Exception):
                await conn.flush()
            conn.writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.writer.wait_closed(), timeout=2)
            if conn.grant_admission is not None:
                _release_optional_upstream(conn)

    async def _forward_h2_stream_over_http1(
        stream_id: int, pending_stream: _Http1FallbackStream
    ) -> None:
        """Stream one HTTP/2 request/response onto an HTTP/1.1-only TLS upstream."""
        conn = pending_stream.prefetched_upstream
        pending_stream.prefetched_upstream = None
        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None
        upload_task: asyncio.Task[None] | None = None
        head_task: asyncio.Task[_Http1Head | None] | None = None
        headers_sent = False
        response_completed = False
        current_task = asyncio.current_task()
        window_event = asyncio.Event()
        h1_window_events[stream_id] = window_event
        try:
            if conn is not None:
                reader, writer = conn
            else:
                reader, writer = await (open_http1_upstream or open_upstream)(
                    _require_grant(stream_id)
                )
            _require_grant(stream_id)
            req = pending_stream.request
            expected_cl = pending_stream.content_length
            declares_trailers = any(
                hdr_name == b"trailer" for hdr_name, _ in pending_stream.regular_headers
            )
            use_chunked_req = not pending_stream.ended_on_headers and (
                expected_cl is None
                or pending_stream.pending_trailers is not None
                or declares_trailers
            )
            pending_stream.use_chunked_req = use_chunked_req
            lines = [
                f"{req.method} {req.path} HTTP/1.1\r\n".encode("latin-1"),
                f"Host: {req.authority}\r\n".encode("latin-1"),
            ]
            for hdr_name, hdr_value in pending_stream.regular_headers:
                if hdr_name in (b"host", b"content-length", b"connection"):
                    continue
                lines.append(hdr_name + b": " + hdr_value + b"\r\n")
            if use_chunked_req:
                lines.append(b"Transfer-Encoding: chunked\r\n")
            elif expected_cl is not None:
                lines.append(f"Content-Length: {expected_cl}\r\n".encode("ascii"))
            elif req.method in ("POST", "PUT", "PATCH"):
                lines.append(b"Content-Length: 0\r\n")
            lines.append(b"Connection: close\r\n\r\n")
            writer.write(b"".join(lines))
            await writer.drain()

            async def _stream_request_body() -> None:
                assert writer is not None
                sent_bytes = 0
                while True:
                    item = await pending_stream.body_queue.get()
                    if item is None:
                        break
                    chunk_bytes, fc_len = item
                    if chunk_bytes:
                        sent_bytes += len(chunk_bytes)
                        if expected_cl is not None and sent_bytes > expected_cl:
                            raise ValueError("request body exceeded Content-Length")
                        if use_chunked_req:
                            writer.write(
                                f"{len(chunk_bytes):x}\r\n".encode("ascii") + chunk_bytes + b"\r\n"
                            )
                        else:
                            writer.write(chunk_bytes)
                        await writer.drain()
                    if fc_len > 0:
                        pending_stream.pending_ack = max(0, pending_stream.pending_ack - fc_len)
                        _safe_ack(client_h2, fc_len, stream_id)
                        await flush_client()
                if pending_stream.trailers_rejected:
                    raise ValueError(
                        "HTTP/1.1 fallback cannot send trailers on Content-Length request "
                        "without a Trailer header"
                    )
                if expected_cl is not None and sent_bytes != expected_cl:
                    raise ValueError("request body shorter than Content-Length")
                if use_chunked_req:
                    trailer_block = [b"0\r\n"]
                    if pending_stream.pending_trailers:
                        for t_name, t_value in pending_stream.pending_trailers:
                            trailer_block.append(t_name + b": " + t_value + b"\r\n")
                    trailer_block.append(b"\r\n")
                    writer.write(b"".join(trailer_block))
                    await writer.drain()

            async def _read_final_head(timeout: float | None) -> _Http1Head | None:
                assert reader is not None
                head_item = await _read_http1_head(reader, timeout=timeout)
                while 100 <= head_item.status_code < 200:
                    if h1_tasks.get(stream_id) is not current_task:
                        return None
                    if head_item.status_code != 101:
                        try:
                            client_h2.send_headers(
                                stream_id,
                                [(b":status", head_item.status_bytes), *head_item.headers],
                                end_stream=False,
                            )
                        except h2.exceptions.H2Error:
                            if h1_tasks.get(stream_id) is current_task:
                                _safe_reset(
                                    client_h2, stream_id, h2.errors.ErrorCodes.INTERNAL_ERROR
                                )
                                await flush_client()
                            return None
                        await flush_client()
                    head_item = await _read_http1_head(reader, timeout=timeout)
                return head_item

            if pending_stream.ended_on_headers:
                head = await _read_final_head(timeout=30)
            else:
                # Stream request body with backpressure while listening for an early
                # final HTTP/1.1 response (e.g. 401/413). The 30s head timeout starts
                # once the upload finishes so large uploads are not cut short.
                upload_task = asyncio.create_task(_stream_request_body())
                head_task = asyncio.create_task(_read_final_head(timeout=None))
                done, _ = await asyncio.wait(
                    {upload_task, head_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if head_task in done:
                    if not upload_task.done():
                        upload_task.cancel()
                        with contextlib.suppress(BaseException):
                            await upload_task
                    head = head_task.result()
                else:
                    upload_exc = upload_task.exception()
                    if upload_exc is not None:
                        if isinstance(upload_exc, OSError):
                            try:
                                head = await asyncio.wait_for(head_task, timeout=2)
                            except (OSError, TimeoutError):
                                head_task.cancel()
                                with contextlib.suppress(BaseException):
                                    await head_task
                                raise upload_exc from None
                        else:
                            head_task.cancel()
                            with contextlib.suppress(BaseException):
                                await head_task
                            raise upload_exc
                    else:
                        try:
                            head = await asyncio.wait_for(head_task, timeout=30)
                        except BaseException:
                            head_task.cancel()
                            with contextlib.suppress(BaseException):
                                await head_task
                            raise

            if head is None or h1_tasks.get(stream_id) is not current_task:
                return
            no_body = (
                req.method == "HEAD" or head.status_code in (204, 304) or head.content_length == 0
            )
            try:
                client_h2.send_headers(
                    stream_id,
                    [(b":status", head.status_bytes), *head.headers],
                    end_stream=no_body,
                )
            except h2.exceptions.H2Error:
                if h1_tasks.get(stream_id) is current_task:
                    _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.INTERNAL_ERROR)
                    await flush_client()
                return
            headers_sent = True
            await flush_client()
            if no_body:
                response_completed = True
                return

            if h1_tasks.get(stream_id) is not current_task:
                return
            state = _OutboundStreamState()
            u2c_states[stream_id] = state

            async def _push_chunk(piece: bytes) -> None:
                if not piece:
                    return
                while (
                    len(state.pending_data) >= _BUF_SIZE
                    and stream_id in u2c_states
                    and h1_tasks.get(stream_id) is current_task
                ):
                    window_event.clear()
                    await asyncio.wait_for(window_event.wait(), timeout=60)
                if stream_id not in u2c_states or h1_tasks.get(stream_id) is not current_task:
                    raise _H1StreamAborted
                state.pending_data.extend(piece)
                _flush_outbound_stream(client_h2, stream_id, state, ack_h2=None, ack_stream_id=0)
                await flush_client()

            response_trailers: list[tuple[bytes, bytes]] = []
            if head.chunked:
                while True:
                    size_line = await asyncio.wait_for(reader.readline(), timeout=60)
                    if not size_line:
                        raise OSError("truncated chunked upstream response")
                    chunk_remaining = int(size_line.split(b";", 1)[0].strip(), 16)
                    if chunk_remaining == 0:
                        raw_resp_trailers: list[tuple[bytes, bytes]] = []
                        while True:
                            trailer_line = await asyncio.wait_for(reader.readline(), timeout=30)
                            if not trailer_line or trailer_line in (b"\r\n", b"\n"):
                                break
                            t_name_raw, sep, t_val_raw = trailer_line.partition(b":")
                            if not sep:
                                raise OSError("malformed chunked response trailer line")
                            raw_resp_trailers.append((t_name_raw.strip(), t_val_raw.strip()))
                        if raw_resp_trailers:
                            try:
                                response_trailers = _filter_h1_trailers(raw_resp_trailers)
                            except ValueError as exc:
                                raise OSError(str(exc)) from None
                        break
                    while chunk_remaining > 0:
                        piece = await asyncio.wait_for(
                            reader.read(min(chunk_remaining, _BUF_SIZE)), timeout=60
                        )
                        if not piece:
                            raise OSError("truncated chunked upstream response")
                        chunk_remaining -= len(piece)
                        await _push_chunk(piece)
                    await asyncio.wait_for(reader.readline(), timeout=30)
            elif head.content_length is not None:
                remaining = head.content_length
                while remaining > 0:
                    piece = await asyncio.wait_for(
                        reader.read(min(remaining, _BUF_SIZE)), timeout=60
                    )
                    if not piece:
                        raise OSError("truncated Content-Length upstream response")
                    remaining -= len(piece)
                    await _push_chunk(piece)
            else:
                while True:
                    piece = await asyncio.wait_for(reader.read(_BUF_SIZE), timeout=60)
                    if not piece:
                        break
                    await _push_chunk(piece)

            if stream_id in u2c_states and h1_tasks.get(stream_id) is current_task:
                if response_trailers:
                    state.pending_trailers = response_trailers
                state.end_stream_pending = True
                response_completed = True
                _flush_outbound_stream(client_h2, stream_id, state, ack_h2=None, ack_stream_id=0)
                if state.ended:
                    u2c_states.pop(stream_id, None)
                await flush_client()
        except (asyncio.CancelledError, _H1StreamAborted):
            u2c_states.pop(stream_id, None)
        except PermissionError as exc:
            logger.warning("BLOCKED-DEST h2->h1://%s:%d - %s", host, port, exc)
            u2c_states.pop(stream_id, None)
            if h1_tasks.get(stream_id) is current_task:
                if not headers_sent:
                    await _send_client_error(
                        stream_id, 403, str(exc), is_grpc=pending_stream.request.is_grpc
                    )
                else:
                    _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.INTERNAL_ERROR)
                    await flush_client()
        except ValueError as exc:
            logger.warning("HTTP/2-to-HTTP/1.1 framing error %s:%d - %s", host, port, exc)
            u2c_states.pop(stream_id, None)
            if h1_tasks.get(stream_id) is current_task:
                if not headers_sent:
                    await _send_client_error(
                        stream_id, 400, str(exc), is_grpc=pending_stream.request.is_grpc
                    )
                else:
                    _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.PROTOCOL_ERROR)
                    await flush_client()
        except Exception as exc:  # noqa: BLE001 — upstream failure maps to 502 or RST_STREAM
            logger.warning("HTTP/2-to-HTTP/1.1 upstream error %s:%d - %s", host, port, exc)
            u2c_states.pop(stream_id, None)
            if h1_tasks.get(stream_id) is current_task:
                if not headers_sent:
                    await _send_client_error(
                        stream_id, 502, str(exc), is_grpc=pending_stream.request.is_grpc
                    )
                else:
                    _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.INTERNAL_ERROR)
                    await flush_client()
        finally:
            if not response_completed:
                u2c_states.pop(stream_id, None)
            if stream_id not in u2c_states:
                _release_grant(stream_id)
            if upload_task is not None and not upload_task.done():
                upload_task.cancel()
                with contextlib.suppress(BaseException):
                    await upload_task
            if head_task is not None and not head_task.done():
                head_task.cancel()
                with contextlib.suppress(BaseException):
                    await head_task
            if h1_fallback_streams.get(stream_id) is pending_stream:
                h1_fallback_streams.pop(stream_id, None)
            if pending_stream.pending_ack > 0:
                _safe_ack(client_h2, pending_stream.pending_ack, stream_id)
                pending_stream.pending_ack = 0
                with contextlib.suppress(Exception):
                    await flush_client()
            if h1_tasks.get(stream_id) is current_task:
                h1_tasks.pop(stream_id, None)
            if h1_window_events.get(stream_id) is window_event:
                h1_window_events.pop(stream_id, None)
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=2)

    async def _spawn_h1_fallback(
        stream_id: int,
        pending_stream: _Http1FallbackStream,
        *,
        client_stream_ended: bool = False,
    ) -> None:
        if len(h1_tasks) >= _MAX_CONCURRENT_HTTP1_FALLBACK_STREAMS:
            if pending_stream.prefetched_upstream is not None:
                pending_stream.prefetched_upstream[1].close()
                pending_stream.prefetched_upstream = None
            if pending_stream.pending_ack > 0:
                _safe_ack(client_h2, pending_stream.pending_ack, stream_id)
                pending_stream.pending_ack = 0
            if not client_stream_ended and not pending_stream.ended_on_headers:
                denied_client_streams.add(stream_id)
            await _send_client_error(
                stream_id,
                503,
                "too many concurrent HTTP/1.1 fallback streams",
                is_grpc=pending_stream.request.is_grpc,
            )
            return
        if not client_stream_ended and not pending_stream.ended_on_headers:
            h1_fallback_streams[stream_id] = pending_stream
        task = asyncio.create_task(_forward_h2_stream_over_http1(stream_id, pending_stream))

        def _cleanup_unclaimed_upstream(_done: asyncio.Task[None]) -> None:
            if pending_stream.prefetched_upstream is not None:
                pending_stream.prefetched_upstream[1].close()
                pending_stream.prefetched_upstream = None

        task.add_done_callback(_cleanup_unclaimed_upstream)
        h1_tasks[stream_id] = task

    def _upstream_has_capacity(conn: _UpstreamH2Conn) -> bool:
        limit = conn.h2_conn.remote_settings.max_concurrent_streams
        return conn.h2_conn.open_outbound_streams < limit

    def _retire_optional_upstream(conn: _UpstreamH2Conn) -> None:
        nonlocal active_upstream
        if active_upstream is conn:
            active_upstream = None
        conn.draining = True
        draining_upstreams.add(conn)
        conn.writer.close()
        if conn.task is not None:
            conn.task.cancel()

    def _release_optional_upstream(conn: _UpstreamH2Conn) -> None:
        if conn.grant_admission is not None:
            conn.grant_admission.close()
            conn.grant_admission = None
        draining_upstreams.discard(conn)
        if not conn.writer.is_closing():
            conn.writer.close()

    async def _ensure_upstream(
        *, force_new: bool = False, admission: GrantAdmission | None = None
    ) -> tuple[
        _UpstreamH2Conn | None,
        tuple[asyncio.StreamReader, asyncio.StreamWriter] | None,
    ]:
        nonlocal active_upstream, upstream_is_http1
        async with upstream_connect_lock:
            if admission is not None:
                admission.require_active()
            if upstream_is_http1:
                return None, None
            if active_upstream is not None and active_upstream.grant_admission is not None:
                try:
                    active_upstream.grant_admission.require_active()
                except PermissionError:
                    _retire_optional_upstream(active_upstream)
            if (
                active_upstream is not None
                and not active_upstream.draining
                and active_upstream.task is not None
                and not active_upstream.task.done()
            ):
                if not force_new and _upstream_has_capacity(active_upstream):
                    if admission is not None and grant_transport_used is not None:
                        grant_transport_used(admission, active_upstream.writer)
                    if admission is None and active_upstream.grant_admission is not None:
                        active_upstream.grant_admission.close()
                        active_upstream.grant_admission = None
                    return active_upstream, None
                # Upstream reached MAX_CONCURRENT_STREAMS (or caller forced a fresh
                # connection): let its in-flight streams drain cleanly and open a new one.
                if active_upstream.up_to_client:
                    active_upstream.draining = True
                    draining_upstreams.add(active_upstream)
                else:
                    active_upstream.task.cancel()
                active_upstream = None
            reader, writer = await open_upstream(admission)
            try:
                if admission is not None:
                    admission.require_active()
            except BaseException:
                writer.close()
                raise
            ssl_obj = writer.get_extra_info("ssl_object")
            selected_alpn = ssl_obj.selected_alpn_protocol() if ssl_obj is not None else None
            if selected_alpn != "h2":
                upstream_is_http1 = True
                return None, (reader, writer)
            up_h2 = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding=None)
            )
            up_h2.initiate_connection()
            up_h2.increment_flow_control_window(
                _CONN_RECV_WINDOW - _STREAM_RECV_WINDOW, stream_id=None
            )
            conn = _UpstreamH2Conn(h2_conn=up_h2, reader=reader, writer=writer)
            try:
                if admission is not None:
                    assert grant_lifecycle is not None
                    conn.grant_admission = grant_lifecycle.admit(
                        host, port, lambda: _retire_optional_upstream(conn)
                    )
                await conn.flush()
                if admission is not None:
                    admission.require_active()
            except BaseException:
                writer.close()
                if conn.grant_admission is not None:
                    conn.grant_admission.close()
                draining_upstreams.discard(conn)
                raise
            conn.task = asyncio.create_task(_upstream_read_loop(conn))
            if conn.grant_admission is not None:
                conn.task.add_done_callback(lambda _: _release_optional_upstream(conn))
            active_upstream = conn
            return conn, None

    async def _admit_stream(stream_id: int, req: ParsedH2Request, admit: _AdmittingStream) -> None:
        """Run credential rewrite and upstream dial without blocking downstream H2 frames."""

        def _mark_denied() -> None:
            if not admit.stream_ended:
                denied_client_streams.add(stream_id)

        try:
            try:
                rewritten_headers, auth_error, auth_status = await asyncio.wait_for(
                    rewrite_auth(req.method, host, req.regular_headers),
                    timeout=_ADMISSION_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 — auth refresh failure maps to 502
                if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                    return
                logger.warning(
                    "Credential rewrite failed for %s https://%s:%d%s - %s",
                    req.method,
                    host,
                    port,
                    req.path,
                    exc,
                )
                admitting_streams.pop(stream_id, None)
                _mark_denied()
                await _send_client_error(stream_id, 502, str(exc), is_grpc=req.is_grpc)
                return

            if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                return
            if auth_error is not None:
                logger.warning(
                    "BLOCKED-H2-CREDENTIAL %s https://%s:%d%s — %s",
                    req.method,
                    host,
                    port,
                    req.path,
                    auth_error,
                )
                admitting_streams.pop(stream_id, None)
                _mark_denied()
                await _send_client_error(stream_id, auth_status, auth_error, is_grpc=req.is_grpc)
                return

            logger.info("ALLOW-H2 %s https://%s:%d%s", req.method, host, port, req.path)
            try:
                up_conn, h1_conn = await _ensure_upstream(admission=_require_grant(stream_id))
            except PermissionError as exc:
                if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                    return
                logger.warning("BLOCKED-DEST h2://%s:%d - %s", host, port, exc)
                admitting_streams.pop(stream_id, None)
                _mark_denied()
                await _send_client_error(stream_id, 403, str(exc), is_grpc=req.is_grpc)
                return
            except Exception as exc:  # noqa: BLE001 — upstream dial failure maps to 502
                if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                    return
                logger.warning("Cannot connect HTTP/2 upstream %s:%d - %s", host, port, exc)
                admitting_streams.pop(stream_id, None)
                _mark_denied()
                await _send_client_error(stream_id, 502, str(exc), is_grpc=req.is_grpc)
                return

            if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                if h1_conn is not None:
                    h1_conn[1].close()
                return

            if up_conn is None:
                # Upstream negotiated HTTP/1.1 instead of HTTP/2.
                if req.is_grpc:
                    if h1_conn is not None:
                        h1_conn[1].close()
                    admitting_streams.pop(stream_id, None)
                    _mark_denied()
                    await _send_client_error(
                        stream_id,
                        502,
                        "upstream does not support HTTP/2 for gRPC",
                        is_grpc=True,
                    )
                    return
                content_length, cl_valid = _parse_single_content_length(rewritten_headers)
                if not cl_valid or (admit.ended_on_headers and content_length not in (None, 0)):
                    if h1_conn is not None:
                        h1_conn[1].close()
                    admitting_streams.pop(stream_id, None)
                    _mark_denied()
                    await _send_client_error(
                        stream_id,
                        400,
                        "invalid Content-Length header",
                        is_grpc=req.is_grpc,
                    )
                    return
                admitting_streams.pop(stream_id, None)
                pending_req_trailers: list[tuple[bytes, bytes]] | None = None
                if admit.pending_trailers is not None:
                    try:
                        pending_req_trailers = _filter_h1_trailers(admit.pending_trailers)
                    except ValueError as exc:
                        if h1_conn is not None:
                            h1_conn[1].close()
                        _mark_denied()
                        await _send_client_error(stream_id, 400, str(exc), is_grpc=req.is_grpc)
                        return
                pending_h1 = _Http1FallbackStream(
                    request=req,
                    regular_headers=rewritten_headers,
                    content_length=content_length,
                    ended_on_headers=admit.ended_on_headers,
                    pending_trailers=pending_req_trailers,
                    prefetched_upstream=h1_conn,
                )
                for chunk_bytes, fc_len in admit.pending_data:
                    pending_h1.body_queue.put_nowait((chunk_bytes, fc_len))
                pending_h1.pending_ack = admit.pending_ack
                admit.pending_ack = 0
                if admit.stream_ended and not admit.ended_on_headers:
                    pending_h1.body_queue.put_nowait(None)
                await _spawn_h1_fallback(
                    stream_id, pending_h1, client_stream_ended=admit.stream_ended
                )
                return

            outbound_headers = build_upstream_h2_headers(req, regular_headers=rewritten_headers)
            try:
                up_stream_id = up_conn.h2_conn.get_next_available_stream_id()
                up_conn.h2_conn.send_headers(
                    up_stream_id,
                    outbound_headers,
                    end_stream=admit.ended_on_headers,
                )
            except h2.exceptions.TooManyStreamsError:
                try:
                    retry_conn, retry_h1 = await _ensure_upstream(
                        force_new=True, admission=_require_grant(stream_id)
                    )
                except PermissionError as exc:
                    if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                        return
                    logger.warning("BLOCKED-DEST h2://%s:%d - %s", host, port, exc)
                    admitting_streams.pop(stream_id, None)
                    _mark_denied()
                    await _send_client_error(stream_id, 403, str(exc), is_grpc=req.is_grpc)
                    return
                except Exception as exc:  # noqa: BLE001 — upstream dial failure maps to 502
                    if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                        return
                    logger.warning(
                        "Cannot open overflow HTTP/2 upstream %s:%d - %s", host, port, exc
                    )
                    admitting_streams.pop(stream_id, None)
                    _mark_denied()
                    await _send_client_error(stream_id, 502, str(exc), is_grpc=req.is_grpc)
                    return
                if admit.cancelled or admitting_streams.get(stream_id) is not admit:
                    if retry_h1 is not None:
                        retry_h1[1].close()
                    return
                if retry_conn is None:
                    if retry_h1 is not None:
                        retry_h1[1].close()
                    admitting_streams.pop(stream_id, None)
                    _mark_denied()
                    _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.REFUSED_STREAM)
                    await flush_client()
                    return
                up_conn = retry_conn
                try:
                    up_stream_id = up_conn.h2_conn.get_next_available_stream_id()
                    up_conn.h2_conn.send_headers(
                        up_stream_id,
                        outbound_headers,
                        end_stream=admit.ended_on_headers,
                    )
                except h2.exceptions.H2Error:
                    admitting_streams.pop(stream_id, None)
                    _mark_denied()
                    _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.REFUSED_STREAM)
                    await flush_client()
                    return
            except h2.exceptions.H2Error as exc:
                logger.warning("Upstream HTTP/2 stream start failed %s:%d - %s", host, port, exc)
                admitting_streams.pop(stream_id, None)
                _mark_denied()
                await _send_client_error(
                    stream_id,
                    502,
                    "upstream HTTP/2 connection unavailable",
                    is_grpc=req.is_grpc,
                )
                return

            admitting_streams.pop(stream_id, None)
            client_stream_conn[stream_id] = up_conn
            up_conn.client_to_up[stream_id] = up_stream_id
            up_conn.up_to_client[up_stream_id] = stream_id
            c2u = _OutboundStreamState(ended=admit.ended_on_headers)
            for chunk_bytes, _fc in admit.pending_data:
                if chunk_bytes:
                    c2u.pending_data.extend(chunk_bytes)
            c2u.pending_ack = admit.pending_ack
            admit.pending_ack = 0
            if admit.pending_trailers is not None:
                c2u.pending_trailers = admit.pending_trailers
            if admit.stream_ended and not c2u.ended:
                c2u.end_stream_pending = True
            up_conn.c2u_states[up_stream_id] = c2u
            u2c_states[stream_id] = _OutboundStreamState()
            if c2u.pending_data or c2u.pending_ack or c2u.end_stream_pending:
                _flush_outbound_stream(
                    up_conn.h2_conn,
                    up_stream_id,
                    c2u,
                    ack_h2=client_h2,
                    ack_stream_id=stream_id,
                )
                _maybe_cleanup(up_conn, stream_id, up_stream_id)
            await up_conn.flush()
            await flush_client()
        except asyncio.CancelledError:
            pass
        finally:
            if admitting_streams.get(stream_id) is admit:
                admitting_streams.pop(stream_id, None)
            if (
                stream_id not in client_stream_conn
                and stream_id not in h1_tasks
                and stream_id not in u2c_states
            ):
                _release_grant(stream_id)
            if admit.pending_ack > 0:
                _safe_ack(client_h2, admit.pending_ack, stream_id)
                admit.pending_ack = 0
                with contextlib.suppress(Exception):
                    await flush_client()

    def _reset_stream(stream_id: int, error_code: int) -> None:
        _release_grant(stream_id)
        denied_client_streams.discard(stream_id)
        admit = admitting_streams.pop(stream_id, None)
        if admit is not None:
            admit.cancelled = True
            if admit.pending_ack > 0:
                _safe_ack(client_h2, admit.pending_ack, stream_id)
                admit.pending_ack = 0
            if admit.task is not None:
                admit.task.cancel()
        pending_h1 = h1_fallback_streams.pop(stream_id, None)
        if pending_h1 is not None:
            if pending_h1.prefetched_upstream is not None:
                pending_h1.prefetched_upstream[1].close()
                pending_h1.prefetched_upstream = None
            if pending_h1.pending_ack > 0:
                _safe_ack(client_h2, pending_h1.pending_ack, stream_id)
                pending_h1.pending_ack = 0
        active_h1 = h1_tasks.pop(stream_id, None)
        if active_h1 is not None:
            active_h1.cancel()
        if (win_ev := h1_window_events.pop(stream_id, None)) is not None:
            win_ev.set()
        up_conn = client_stream_conn.get(stream_id)
        up_sid = up_conn.client_to_up.get(stream_id) if up_conn is not None else None
        if up_conn is not None and up_sid is not None:
            _safe_reset(up_conn.h2_conn, up_sid, error_code)
            _cleanup_stream_pair(up_conn, stream_id, up_sid)
        else:
            u2c_states.pop(stream_id, None)

    def _retire_grant_stream(stream_id: int) -> None:
        _reset_stream(stream_id, h2.errors.ErrorCodes.CANCEL)
        _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.CANCEL)
        # Small reset frames need no background task; existing pumps handle backpressure.
        with contextlib.suppress(ConnectionError, RuntimeError):
            client_writer.write(client_h2.data_to_send())
        conns = list(draining_upstreams)
        if active_upstream is not None:
            conns.append(active_upstream)
        for conn in conns:
            with contextlib.suppress(ConnectionError, RuntimeError):
                conn.writer.write(conn.h2_conn.data_to_send())

    async def _process_client_bytes(chunk: bytes) -> bool:
        try:
            events = client_h2.receive_data(chunk)
        except h2.exceptions.ProtocolError as exc:
            logger.warning("Client HTTP/2 protocol error for %s:%d - %s", host, port, exc)
            await flush_client()
            return False

        for event in events:
            if isinstance(event, h2.events.RequestReceived):
                stream_id = event.stream_id
                has_more_frames = event.stream_ended is None

                def _mark_denied(sid: int = stream_id, pending: bool = has_more_frames) -> None:
                    if pending:
                        denied_client_streams.add(sid)

                try:
                    req = validate_h2_request_headers(
                        event.headers, connect_host=host, connect_port=port
                    )
                except H2RequestRejected as exc:
                    logger.warning("BLOCKED-H2-HEADER https://%s:%d — %s", host, port, exc.reason)
                    _mark_denied()
                    await _send_client_error(stream_id, 403, exc.reason, is_grpc=exc.is_grpc)
                    continue

                baseline = check_request(
                    rules, req.method, host, req.path, port=port, is_grpc=req.is_grpc
                )
                if not (
                    baseline
                    or (
                        grant_lifecycle is not None
                        and check_request(
                            optional_rules or [],
                            req.method,
                            host,
                            req.path,
                            port=port,
                            is_grpc=req.is_grpc,
                        )
                        and grant_lifecycle.grants.allows(host, port)
                    )
                ) or (
                    host_policy_check is not None
                    and not host_policy_allows(host_policy_check, host, port)
                ):
                    logger.warning(
                        "BLOCKED-H2 %s https://%s:%d%s", req.method, host, port, req.path
                    )
                    _mark_denied()
                    msg = f"{req.method} https://{host}:{port}{req.path} denied by policy"
                    await _send_client_error(stream_id, 403, msg, is_grpc=req.is_grpc)
                    continue

                if len(admitting_streams) >= _MAX_CONCURRENT_STREAMS:
                    _mark_denied()
                    _safe_reset(client_h2, stream_id, h2.errors.ErrorCodes.REFUSED_STREAM)
                    continue

                if not baseline and grant_lifecycle is not None:
                    try:
                        grant_admissions[stream_id] = grant_lifecycle.admit(
                            host, port, lambda sid=stream_id: _retire_grant_stream(sid)
                        )
                    except PermissionError as exc:
                        _mark_denied()
                        await _send_client_error(stream_id, 403, str(exc), is_grpc=req.is_grpc)
                        continue

                ended_on_headers = event.stream_ended is not None
                admit = _AdmittingStream(
                    ended_on_headers=ended_on_headers,
                    stream_ended=ended_on_headers,
                )
                admitting_streams[stream_id] = admit
                admit.task = asyncio.create_task(_admit_stream(stream_id, req, admit))
            elif isinstance(event, h2.events.DataReceived):
                stream_id = event.stream_id
                admit = admitting_streams.get(stream_id)
                if admit is not None:
                    admit.pending_data.append((event.data, event.flow_controlled_length))
                    admit.pending_ack += event.flow_controlled_length
                    continue
                pending_h1 = h1_fallback_streams.get(stream_id)
                if pending_h1 is not None:
                    pending_h1.pending_ack += event.flow_controlled_length
                    pending_h1.body_queue.put_nowait((event.data, event.flow_controlled_length))
                    continue
                up_conn = client_stream_conn.get(stream_id)
                up_sid = up_conn.client_to_up.get(stream_id) if up_conn is not None else None
                if up_conn is None or up_sid is None:
                    _safe_ack(client_h2, event.flow_controlled_length, stream_id)
                else:
                    c2u = up_conn.c2u_states[up_sid]
                    if event.data:
                        c2u.pending_data.extend(event.data)
                    c2u.pending_ack += event.flow_controlled_length
                    _flush_outbound_stream(
                        up_conn.h2_conn,
                        up_sid,
                        c2u,
                        ack_h2=client_h2,
                        ack_stream_id=stream_id,
                    )
            elif isinstance(event, h2.events.TrailersReceived):
                admit = admitting_streams.get(event.stream_id)
                if admit is not None:
                    admit.pending_trailers = _filter_h2_headers(event.headers)
                    admit.stream_ended = True
                    continue
                pending_h1 = h1_fallback_streams.pop(event.stream_id, None)
                if pending_h1 is not None:
                    if not pending_h1.use_chunked_req:
                        pending_h1.trailers_rejected = True
                    else:
                        try:
                            pending_h1.pending_trailers = _filter_h1_trailers(event.headers)
                        except ValueError:
                            pending_h1.trailers_rejected = True
                    pending_h1.body_queue.put_nowait(None)
                    continue
                up_conn = client_stream_conn.get(event.stream_id)
                up_sid = up_conn.client_to_up.get(event.stream_id) if up_conn is not None else None
                if up_conn is not None and up_sid is not None:
                    c2u = up_conn.c2u_states[up_sid]
                    c2u.pending_trailers = _filter_h2_headers(event.headers)
                    c2u.end_stream_pending = True
                    _flush_outbound_stream(
                        up_conn.h2_conn,
                        up_sid,
                        c2u,
                        ack_h2=client_h2,
                        ack_stream_id=event.stream_id,
                    )
                    _maybe_cleanup(up_conn, event.stream_id, up_sid)
            elif isinstance(event, h2.events.StreamEnded):
                stream_id = event.stream_id
                admit = admitting_streams.get(stream_id)
                if admit is not None:
                    admit.stream_ended = True
                    continue
                pending_h1 = h1_fallback_streams.pop(stream_id, None)
                if pending_h1 is not None:
                    pending_h1.body_queue.put_nowait(None)
                    continue
                if stream_id in denied_client_streams:
                    denied_client_streams.discard(stream_id)
                    continue
                up_conn = client_stream_conn.get(stream_id)
                up_sid = up_conn.client_to_up.get(stream_id) if up_conn is not None else None
                if up_conn is not None and up_sid is not None:
                    c2u = up_conn.c2u_states.get(up_sid)
                    if c2u is not None and not c2u.ended:
                        c2u.end_stream_pending = True
                        _flush_outbound_stream(
                            up_conn.h2_conn,
                            up_sid,
                            c2u,
                            ack_h2=client_h2,
                            ack_stream_id=stream_id,
                        )
                    _maybe_cleanup(up_conn, stream_id, up_sid)
            elif isinstance(event, h2.events.WindowUpdated):

                def _flush_u2c_target(client_sid: int, state: _OutboundStreamState) -> None:
                    up_conn = client_stream_conn.get(client_sid)
                    up_sid = up_conn.client_to_up.get(client_sid) if up_conn is not None else None
                    _flush_outbound_stream(
                        client_h2,
                        client_sid,
                        state,
                        ack_h2=up_conn.h2_conn
                        if up_conn is not None and up_sid is not None
                        else None,
                        ack_stream_id=up_sid or 0,
                    )
                    if up_conn is not None and up_sid is not None:
                        _maybe_cleanup(up_conn, client_sid, up_sid)
                    else:
                        if state.ended:
                            u2c_states.pop(client_sid, None)
                            _release_grant(client_sid)
                        if (win_ev := h1_window_events.get(client_sid)) is not None:
                            win_ev.set()

                if event.stream_id == 0:
                    for client_sid, state in list(u2c_states.items()):
                        _flush_u2c_target(client_sid, state)
                else:
                    state = u2c_states.get(event.stream_id)
                    if state is not None:
                        _flush_u2c_target(event.stream_id, state)
            elif isinstance(event, h2.events.RemoteSettingsChanged):
                if h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in event.changed_settings:
                    for client_sid, state in list(u2c_states.items()):
                        up_conn = client_stream_conn.get(client_sid)
                        up_sid = (
                            up_conn.client_to_up.get(client_sid) if up_conn is not None else None
                        )
                        _flush_outbound_stream(
                            client_h2,
                            client_sid,
                            state,
                            ack_h2=(
                                up_conn.h2_conn
                                if up_conn is not None and up_sid is not None
                                else None
                            ),
                            ack_stream_id=up_sid or 0,
                        )
                        if up_conn is not None and up_sid is not None:
                            _maybe_cleanup(up_conn, client_sid, up_sid)
                        else:
                            if state.ended:
                                u2c_states.pop(client_sid, None)
                                _release_grant(client_sid)
                            if (win_ev := h1_window_events.get(client_sid)) is not None:
                                win_ev.set()
            elif isinstance(event, h2.events.StreamReset):
                _reset_stream(event.stream_id, event.error_code)
            elif isinstance(event, h2.events.ConnectionTerminated):
                return False

        await flush_client()
        await flush_all_upstreams()
        return True

    try:
        await flush_client()
        if initial_data and not await _process_client_bytes(initial_data):
            return
        while True:
            chunk = await client_reader.read(_BUF_SIZE)
            if not chunk:
                break
            if not await _process_client_bytes(chunk):
                break
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        for admission in grant_admissions.values():
            admission.close()
        grant_admissions.clear()
        admit_tasks = [a.task for a in admitting_streams.values() if a.task is not None]
        for admit in admitting_streams.values():
            admit.cancelled = True
        admitting_streams.clear()
        for task in admit_tasks:
            task.cancel()
        if admit_tasks:
            await asyncio.gather(*admit_tasks, return_exceptions=True)
        for pending_h1 in h1_fallback_streams.values():
            if pending_h1.prefetched_upstream is not None:
                pending_h1.prefetched_upstream[1].close()
        h1_fallback_streams.clear()
        for win_ev in h1_window_events.values():
            win_ev.set()
        h1_pending_tasks = list(h1_tasks.values())
        h1_tasks.clear()
        for task in h1_pending_tasks:
            task.cancel()
        if h1_pending_tasks:
            await asyncio.gather(*h1_pending_tasks, return_exceptions=True)
        all_conns = list(draining_upstreams)
        if active_upstream is not None:
            all_conns.append(active_upstream)
        for conn in all_conns:
            if conn.task is not None:
                conn.task.cancel()
        for conn in all_conns:
            if conn.task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await conn.task
