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
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import quote

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings

from omnigent.inner.egress.rules import EgressRule, check_request, is_dns_safe_host

logger = logging.getLogger(__name__)

_BUF_SIZE = 65536
_MIN_PRINTABLE_BYTE = 0x20
_DEL_BYTE = 0x7F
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
    403: "Forbidden",
    502: "Bad Gateway",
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


@dataclass
class _Http1FallbackStream:
    """Buffered inbound HTTP/2 stream waiting to forward over an HTTP/1.1 upstream."""

    request: ParsedH2Request
    regular_headers: list[tuple[bytes, bytes]]
    body: bytearray = field(default_factory=bytearray)
    prefetched_upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None


async def _read_http1_response(
    reader: asyncio.StreamReader, *, method: str
) -> tuple[bytes, list[tuple[bytes, bytes]], bytes]:
    """Read one HTTP/1.1 response (handling Content-Length, chunked, and EOF)."""
    status_line = await asyncio.wait_for(reader.readline(), timeout=30)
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
        if name in _HOP_BY_HOP_HEADERS:
            continue
        raw_headers.append((name, value))

    if method == "HEAD" or status_code in (204, 304) or 100 <= status_code < 200:
        body = b""
    elif chunked:
        chunks = bytearray()
        while True:
            size_line = await asyncio.wait_for(reader.readline(), timeout=60)
            if not size_line:
                break
            size_hex = size_line.split(b";", 1)[0].strip()
            chunk_size = int(size_hex, 16)
            if chunk_size == 0:
                while True:
                    trailer_line = await asyncio.wait_for(reader.readline(), timeout=30)
                    if not trailer_line or trailer_line in (b"\r\n", b"\n"):
                        break
                break
            chunks.extend(await asyncio.wait_for(reader.readexactly(chunk_size), timeout=60))
            await asyncio.wait_for(reader.readline(), timeout=30)
        body = bytes(chunks)
    elif content_length is not None:
        body = (
            await asyncio.wait_for(reader.readexactly(content_length), timeout=60)
            if content_length > 0
            else b""
        )
    else:
        buf = bytearray()
        while True:
            chunk = await asyncio.wait_for(reader.read(_BUF_SIZE), timeout=60)
            if not chunk:
                break
            buf.extend(chunk)
        body = bytes(buf)

    if chunked:
        raw_headers = [(k, v) for k, v in raw_headers if k != b"content-length"]
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))
    return status_bytes, raw_headers, body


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
    [],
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
    rewrite_auth: AuthHeaderRewriter,
) -> None:
    """Terminate inbound HTTP/2, enforce L7 rules per stream, and relay upstream."""
    client_h2 = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False, header_encoding=None)
    )
    client_h2.initiate_connection()

    client_write_lock = asyncio.Lock()
    upstream_write_lock = asyncio.Lock()
    upstream_connect_lock = asyncio.Lock()

    upstream_h2: h2.connection.H2Connection | None = None
    upstream_reader: asyncio.StreamReader | None = None
    upstream_writer: asyncio.StreamWriter | None = None
    upstream_task: asyncio.Task[None] | None = None
    upstream_is_http1 = False

    client_to_upstream: dict[int, int] = {}
    upstream_to_client: dict[int, int] = {}
    denied_client_streams: set[int] = set()
    c2u_states: dict[int, _OutboundStreamState] = {}
    u2c_states: dict[int, _OutboundStreamState] = {}
    h1_fallback_streams: dict[int, _Http1FallbackStream] = {}
    h1_tasks: set[asyncio.Task[None]] = set()

    async def flush_client() -> None:
        async with client_write_lock:
            pending = client_h2.data_to_send()
            if pending:
                client_writer.write(pending)
                await client_writer.drain()

    async def flush_upstream() -> None:
        if upstream_h2 is None or upstream_writer is None:
            return
        async with upstream_write_lock:
            pending = upstream_h2.data_to_send()
            if pending:
                upstream_writer.write(pending)
                await upstream_writer.drain()

    def _safe_reset(conn: h2.connection.H2Connection, stream_id: int, error_code: int) -> None:
        with contextlib.suppress(h2.exceptions.H2Error):
            conn.reset_stream(stream_id, error_code=error_code)

    def _safe_ack(conn: h2.connection.H2Connection | None, size: int, stream_id: int) -> None:
        if conn is None or size <= 0:
            return
        with contextlib.suppress(h2.exceptions.H2Error, ValueError):
            conn.acknowledge_received_data(size, stream_id)

    def _cleanup_stream_pair(client_stream_id: int, up_stream_id: int) -> None:
        client_to_upstream.pop(client_stream_id, None)
        upstream_to_client.pop(up_stream_id, None)
        c2u_states.pop(up_stream_id, None)
        u2c_states.pop(client_stream_id, None)

    def _maybe_cleanup(client_stream_id: int, up_stream_id: int) -> None:
        c2u = c2u_states.get(up_stream_id)
        u2c = u2c_states.get(client_stream_id)
        if c2u is not None and c2u.ended and u2c is not None and u2c.ended:
            _cleanup_stream_pair(client_stream_id, up_stream_id)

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
        headers, body = build_h2_error_response(status, message, is_grpc=is_grpc)
        with contextlib.suppress(h2.exceptions.H2Error):
            client_h2.send_headers(stream_id, headers, end_stream=body is None)
            if body is not None:
                client_h2.send_data(stream_id, body, end_stream=True)
        await flush_client()

    async def _upstream_read_loop(
        reader: asyncio.StreamReader,
        up_h2: h2.connection.H2Connection,
    ) -> None:
        try:
            while True:
                data = await reader.read(_BUF_SIZE)
                if not data:
                    break
                try:
                    events = up_h2.receive_data(data)
                except h2.exceptions.ProtocolError as exc:
                    logger.warning(
                        "Upstream HTTP/2 protocol error for %s:%d - %s", host, port, exc
                    )
                    break

                terminated = False
                for event in events:
                    if isinstance(event, h2.events.InformationalResponseReceived):
                        client_sid = upstream_to_client.get(event.stream_id)
                        if client_sid is not None:
                            with contextlib.suppress(h2.exceptions.H2Error):
                                client_h2.send_headers(
                                    client_sid, _filter_h2_headers(event.headers), end_stream=False
                                )
                    elif isinstance(event, h2.events.ResponseReceived):
                        client_sid = upstream_to_client.get(event.stream_id)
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
                                _maybe_cleanup(client_sid, event.stream_id)
                    elif isinstance(event, h2.events.DataReceived):
                        client_sid = upstream_to_client.get(event.stream_id)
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
                        client_sid = upstream_to_client.get(event.stream_id)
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
                            _maybe_cleanup(client_sid, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        client_sid = upstream_to_client.get(event.stream_id)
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
                            _maybe_cleanup(client_sid, event.stream_id)
                    elif isinstance(event, h2.events.WindowUpdated):
                        if event.stream_id == 0:
                            for up_sid, state in list(c2u_states.items()):
                                client_sid = upstream_to_client.get(up_sid)
                                if client_sid is not None:
                                    _flush_outbound_stream(
                                        up_h2,
                                        up_sid,
                                        state,
                                        ack_h2=client_h2,
                                        ack_stream_id=client_sid,
                                    )
                                    _maybe_cleanup(client_sid, up_sid)
                        else:
                            state = c2u_states.get(event.stream_id)
                            client_sid = upstream_to_client.get(event.stream_id)
                            if state is not None and client_sid is not None:
                                _flush_outbound_stream(
                                    up_h2,
                                    event.stream_id,
                                    state,
                                    ack_h2=client_h2,
                                    ack_stream_id=client_sid,
                                )
                                _maybe_cleanup(client_sid, event.stream_id)
                    elif isinstance(event, h2.events.RemoteSettingsChanged):
                        if h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in event.changed_settings:
                            for up_sid, state in list(c2u_states.items()):
                                client_sid = upstream_to_client.get(up_sid)
                                if client_sid is not None:
                                    _flush_outbound_stream(
                                        up_h2,
                                        up_sid,
                                        state,
                                        ack_h2=client_h2,
                                        ack_stream_id=client_sid,
                                    )
                                    _maybe_cleanup(client_sid, up_sid)
                    elif isinstance(event, h2.events.StreamReset):
                        client_sid = upstream_to_client.get(event.stream_id)
                        if client_sid is not None:
                            _safe_reset(client_h2, client_sid, event.error_code)
                            _cleanup_stream_pair(client_sid, event.stream_id)
                    elif isinstance(event, h2.events.ConnectionTerminated):
                        terminated = True
                        break

                await flush_client()
                await flush_upstream()
                if terminated:
                    break
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception:
            logger.exception("Unexpected error reading HTTP/2 upstream %s:%d", host, port)
        finally:
            # Reset any in-flight client streams whose upstream died unexpectedly.
            for up_sid, client_sid in list(upstream_to_client.items()):
                _safe_reset(client_h2, client_sid, h2.errors.ErrorCodes.INTERNAL_ERROR)
                _cleanup_stream_pair(client_sid, up_sid)
            with contextlib.suppress(Exception):
                await flush_client()

    async def _forward_h2_stream_over_http1(
        stream_id: int, pending_stream: _Http1FallbackStream
    ) -> None:
        """Translate one HTTP/2 stream onto an HTTP/1.1-only TLS upstream."""
        conn = pending_stream.prefetched_upstream
        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None
        try:
            if conn is not None:
                reader, writer = conn
            else:
                reader, writer = await open_upstream()
            req = pending_stream.request
            body = bytes(pending_stream.body)
            lines = [
                f"{req.method} {req.path} HTTP/1.1\r\n".encode("latin-1"),
                f"Host: {req.authority}\r\n".encode("latin-1"),
            ]
            for hdr_name, hdr_value in pending_stream.regular_headers:
                if hdr_name in (b"host", b"content-length", b"connection"):
                    continue
                lines.append(hdr_name + b": " + hdr_value + b"\r\n")
            if body or req.method in ("POST", "PUT", "PATCH"):
                lines.append(f"Content-Length: {len(body)}\r\n".encode("ascii"))
            lines.append(b"Connection: close\r\n\r\n")
            writer.write(b"".join(lines))
            if body:
                writer.write(body)
            await writer.drain()

            status_bytes, resp_headers, resp_body = await _read_http1_response(
                reader, method=req.method
            )
            h2_resp_headers = [(b":status", status_bytes), *resp_headers]
            with contextlib.suppress(h2.exceptions.H2Error):
                client_h2.send_headers(stream_id, h2_resp_headers, end_stream=not resp_body)
            if resp_body:
                state = _OutboundStreamState(
                    pending_data=bytearray(resp_body),
                    end_stream_pending=True,
                )
                u2c_states[stream_id] = state
                _flush_outbound_stream(client_h2, stream_id, state, ack_h2=None, ack_stream_id=0)
                if state.ended:
                    u2c_states.pop(stream_id, None)
            await flush_client()
        except PermissionError as exc:
            logger.warning("BLOCKED-DEST h2->h1://%s:%d - %s", host, port, exc)
            await _send_client_error(
                stream_id, 403, str(exc), is_grpc=pending_stream.request.is_grpc
            )
        except Exception as exc:  # noqa: BLE001 — upstream failure maps to 502
            logger.warning("HTTP/2-to-HTTP/1.1 upstream error %s:%d - %s", host, port, exc)
            await _send_client_error(
                stream_id, 502, str(exc), is_grpc=pending_stream.request.is_grpc
            )
        finally:
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=2)

    def _spawn_h1_fallback(stream_id: int, pending_stream: _Http1FallbackStream) -> None:
        task = asyncio.create_task(_forward_h2_stream_over_http1(stream_id, pending_stream))
        h1_tasks.add(task)
        task.add_done_callback(h1_tasks.discard)

    async def _ensure_upstream() -> tuple[
        h2.connection.H2Connection | None,
        tuple[asyncio.StreamReader, asyncio.StreamWriter] | None,
    ]:
        nonlocal upstream_h2, upstream_reader, upstream_writer, upstream_task, upstream_is_http1
        async with upstream_connect_lock:
            if upstream_is_http1:
                return None, None
            if upstream_h2 is not None and upstream_task is not None and not upstream_task.done():
                return upstream_h2, None
            if upstream_writer is not None:
                upstream_writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(upstream_writer.wait_closed(), timeout=2)
                upstream_writer = None
                upstream_reader = None
                upstream_h2 = None
            reader, writer = await open_upstream()
            ssl_obj = writer.get_extra_info("ssl_object")
            selected_alpn = ssl_obj.selected_alpn_protocol() if ssl_obj is not None else None
            if selected_alpn != "h2":
                # Upstream only speaks HTTP/1.1; translate HTTP/2 streams onto HTTP/1.1.
                upstream_is_http1 = True
                return None, (reader, writer)
            up_h2 = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding=None)
            )
            up_h2.initiate_connection()
            upstream_reader = reader
            upstream_writer = writer
            upstream_h2 = up_h2
            await flush_upstream()
            upstream_task = asyncio.create_task(_upstream_read_loop(reader, up_h2))
            return up_h2, None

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

                if not check_request(
                    rules, req.method, host, req.path, port=port, is_grpc=req.is_grpc
                ):
                    logger.warning(
                        "BLOCKED-H2 %s https://%s:%d%s", req.method, host, port, req.path
                    )
                    _mark_denied()
                    msg = f"{req.method} https://{host}:{port}{req.path} denied by policy"
                    await _send_client_error(stream_id, 403, msg, is_grpc=req.is_grpc)
                    continue

                rewritten_headers, auth_error, auth_status = await rewrite_auth(
                    req.method, host, req.regular_headers
                )
                if auth_error is not None:
                    logger.warning(
                        "BLOCKED-H2-CREDENTIAL %s https://%s:%d%s — %s",
                        req.method,
                        host,
                        port,
                        req.path,
                        auth_error,
                    )
                    _mark_denied()
                    await _send_client_error(
                        stream_id, auth_status, auth_error, is_grpc=req.is_grpc
                    )
                    continue

                logger.info("ALLOW-H2 %s https://%s:%d%s", req.method, host, port, req.path)
                try:
                    up_h2, h1_conn = await _ensure_upstream()
                except PermissionError as exc:
                    logger.warning("BLOCKED-DEST h2://%s:%d - %s", host, port, exc)
                    _mark_denied()
                    await _send_client_error(stream_id, 403, str(exc), is_grpc=req.is_grpc)
                    continue
                except Exception as exc:  # noqa: BLE001 — upstream dial failure maps to 502
                    logger.warning("Cannot connect HTTP/2 upstream %s:%d - %s", host, port, exc)
                    _mark_denied()
                    await _send_client_error(stream_id, 502, str(exc), is_grpc=req.is_grpc)
                    continue

                if up_h2 is None:
                    # Upstream negotiated HTTP/1.1 instead of HTTP/2.
                    if req.is_grpc:
                        if h1_conn is not None:
                            h1_conn[1].close()
                        _mark_denied()
                        await _send_client_error(
                            stream_id,
                            502,
                            "upstream does not support HTTP/2 for gRPC",
                            is_grpc=True,
                        )
                        continue
                    pending_h1 = _Http1FallbackStream(
                        request=req,
                        regular_headers=rewritten_headers,
                        prefetched_upstream=h1_conn,
                    )
                    if event.stream_ended is not None:
                        _spawn_h1_fallback(stream_id, pending_h1)
                    else:
                        h1_fallback_streams[stream_id] = pending_h1
                    continue

                try:
                    up_stream_id = up_h2.get_next_available_stream_id()
                    outbound_headers = build_upstream_h2_headers(
                        req, regular_headers=rewritten_headers
                    )
                    up_h2.send_headers(
                        up_stream_id,
                        outbound_headers,
                        end_stream=event.stream_ended is not None,
                    )
                except h2.exceptions.H2Error as exc:
                    logger.warning(
                        "Upstream HTTP/2 stream start failed %s:%d - %s", host, port, exc
                    )
                    _mark_denied()
                    await _send_client_error(
                        stream_id,
                        502,
                        "upstream HTTP/2 connection unavailable",
                        is_grpc=req.is_grpc,
                    )
                    continue
                client_to_upstream[stream_id] = up_stream_id
                upstream_to_client[up_stream_id] = stream_id
                c2u_state = _OutboundStreamState(ended=event.stream_ended is not None)
                c2u_states[up_stream_id] = c2u_state
                u2c_states[stream_id] = _OutboundStreamState()
            elif isinstance(event, h2.events.DataReceived):
                stream_id = event.stream_id
                pending_h1 = h1_fallback_streams.get(stream_id)
                if pending_h1 is not None:
                    if event.data:
                        pending_h1.body.extend(event.data)
                    _safe_ack(client_h2, event.flow_controlled_length, stream_id)
                    continue
                up_sid = client_to_upstream.get(stream_id)
                if up_sid is None or upstream_h2 is None:
                    _safe_ack(client_h2, event.flow_controlled_length, stream_id)
                else:
                    c2u = c2u_states[up_sid]
                    if event.data:
                        c2u.pending_data.extend(event.data)
                    c2u.pending_ack += event.flow_controlled_length
                    _flush_outbound_stream(
                        upstream_h2,
                        up_sid,
                        c2u,
                        ack_h2=client_h2,
                        ack_stream_id=stream_id,
                    )
            elif isinstance(event, h2.events.TrailersReceived):
                up_sid = client_to_upstream.get(event.stream_id)
                if up_sid is not None and upstream_h2 is not None:
                    c2u = c2u_states[up_sid]
                    c2u.pending_trailers = _filter_h2_headers(event.headers)
                    c2u.end_stream_pending = True
                    _flush_outbound_stream(
                        upstream_h2,
                        up_sid,
                        c2u,
                        ack_h2=client_h2,
                        ack_stream_id=event.stream_id,
                    )
                    _maybe_cleanup(event.stream_id, up_sid)
            elif isinstance(event, h2.events.StreamEnded):
                stream_id = event.stream_id
                pending_h1 = h1_fallback_streams.pop(stream_id, None)
                if pending_h1 is not None:
                    _spawn_h1_fallback(stream_id, pending_h1)
                    continue
                if stream_id in denied_client_streams:
                    denied_client_streams.discard(stream_id)
                    continue
                up_sid = client_to_upstream.get(stream_id)
                if up_sid is not None and upstream_h2 is not None:
                    c2u = c2u_states.get(up_sid)
                    if c2u is not None and not c2u.ended:
                        c2u.end_stream_pending = True
                        _flush_outbound_stream(
                            upstream_h2,
                            up_sid,
                            c2u,
                            ack_h2=client_h2,
                            ack_stream_id=stream_id,
                        )
                    _maybe_cleanup(stream_id, up_sid)
            elif isinstance(event, h2.events.WindowUpdated):

                def _flush_u2c_target(client_sid: int, state: _OutboundStreamState) -> None:
                    up_sid = client_to_upstream.get(client_sid)
                    _flush_outbound_stream(
                        client_h2,
                        client_sid,
                        state,
                        ack_h2=upstream_h2 if up_sid is not None else None,
                        ack_stream_id=up_sid or 0,
                    )
                    if up_sid is not None:
                        _maybe_cleanup(client_sid, up_sid)
                    elif state.ended:
                        u2c_states.pop(client_sid, None)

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
                        up_sid = client_to_upstream.get(client_sid)
                        _flush_outbound_stream(
                            client_h2,
                            client_sid,
                            state,
                            ack_h2=upstream_h2 if up_sid is not None else None,
                            ack_stream_id=up_sid or 0,
                        )
                        if up_sid is not None:
                            _maybe_cleanup(client_sid, up_sid)
                        elif state.ended:
                            u2c_states.pop(client_sid, None)
            elif isinstance(event, h2.events.StreamReset):
                stream_id = event.stream_id
                denied_client_streams.discard(stream_id)
                pending_h1 = h1_fallback_streams.pop(stream_id, None)
                if pending_h1 is not None and pending_h1.prefetched_upstream is not None:
                    pending_h1.prefetched_upstream[1].close()
                u2c_states.pop(stream_id, None)
                up_sid = client_to_upstream.get(stream_id)
                if up_sid is not None and upstream_h2 is not None:
                    _safe_reset(upstream_h2, up_sid, event.error_code)
                    _cleanup_stream_pair(stream_id, up_sid)
            elif isinstance(event, h2.events.ConnectionTerminated):
                return False

        await flush_client()
        await flush_upstream()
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
        for pending_h1 in h1_fallback_streams.values():
            if pending_h1.prefetched_upstream is not None:
                pending_h1.prefetched_upstream[1].close()
        h1_fallback_streams.clear()
        for task in list(h1_tasks):
            task.cancel()
        if h1_tasks:
            await asyncio.gather(*h1_tasks, return_exceptions=True)
        if upstream_task is not None:
            upstream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await upstream_task
        if upstream_writer is not None:
            upstream_writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(upstream_writer.wait_closed(), timeout=2)
