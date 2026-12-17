"""Shared HTTP/2 CONNECT client and DNS stub helpers for egress tests."""

from __future__ import annotations

import socket
import ssl
from collections.abc import Callable, Sequence
from pathlib import Path

import h2.config
import h2.connection
import h2.events


def resolve_to_ips(ips: Sequence[str]):
    """Build a ``loop.getaddrinfo`` stub returning one entry per IP in *ips*."""

    async def _fake_getaddrinfo(
        host: str, port: int, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ):
        del host, family, type, proto, flags
        results = []
        for ip in ips:
            af = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if af == socket.AF_INET6 else (ip, port)
            results.append((af, socket.SOCK_STREAM, 6, "", sockaddr))
        return results

    return _fake_getaddrinfo


def unused_tcp_port() -> int:
    """Bind an ephemeral loopback port and close it so tests can exercise refused dials."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def https_connect_request(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    request: bytes,
) -> bytes:
    """Send one HTTP/1.1 request over a CONNECT MITM TLS tunnel."""
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        sock.sendall(
            f"CONNECT {connect_target} HTTP/1.1\r\nHost: {connect_target}\r\n\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        if not head.startswith(b"HTTP/1.1 200"):
            return head
        ctx = ssl.create_default_context(cafile=str(ca_bundle_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["http/1.1"])
        tls = ctx.wrap_socket(sock, server_hostname=server_hostname)
        try:
            tls.sendall(request)
            out = bytearray()
            while chunk := tls.recv(4096):
                out.extend(chunk)
            return bytes(out)
        finally:
            tls.close()
    finally:
        sock.close()


def plain_http_proxy_request(proxy_port: int, request: bytes) -> bytes:
    """Send one raw HTTP/1.1 request directly to the proxy TCP port."""
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        sock.sendall(request)
        out = bytearray()
        while chunk := sock.recv(4096):
            out.extend(chunk)
        return bytes(out)
    finally:
        sock.close()


def h2_client_exchange(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    request_headers: list[tuple[str, str]],
    request_body: bytes = b"",
    request_trailers: list[tuple[str, str]] | None = None,
    on_data: Callable[[bytes], None] | None = None,
    reset_code_out: list[int] | None = None,
) -> tuple[dict[str, str], bytes, dict[str, str]]:
    """Open an HTTP/2 CONNECT MITM tunnel and exchange one request/response stream."""
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        sock.sendall(
            f"CONNECT {connect_target} HTTP/1.1\r\nHost: {connect_target}\r\n\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        assert head.startswith(b"HTTP/1.1 200"), f"CONNECT rejected: {head!r}"

        ctx = ssl.create_default_context(cafile=str(ca_bundle_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["h2"])
        tls = ctx.wrap_socket(sock, server_hostname=server_hostname)
        try:
            assert tls.selected_alpn_protocol() == "h2"
            conn = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
            )
            conn.initiate_connection()
            stream_id = conn.get_next_available_stream_id()
            has_more = bool(request_body) or bool(request_trailers)
            conn.send_headers(stream_id, request_headers, end_stream=not has_more)
            tls.sendall(conn.data_to_send())

            pending_body = bytearray(request_body)
            pending_trailers = list(request_trailers) if request_trailers else None
            sent_end = not has_more

            def _pump_outbound() -> None:
                nonlocal pending_trailers, sent_end
                while pending_body:
                    window = conn.local_flow_control_window(stream_id)
                    if window <= 0:
                        break
                    chunk_len = min(len(pending_body), window, conn.max_outbound_frame_size)
                    piece = bytes(pending_body[:chunk_len])
                    del pending_body[:chunk_len]
                    end_now = not pending_body and pending_trailers is None
                    conn.send_data(stream_id, piece, end_stream=end_now)
                    if end_now:
                        sent_end = True
                if not pending_body and not sent_end and pending_trailers is not None:
                    conn.send_headers(stream_id, pending_trailers, end_stream=True)
                    pending_trailers = None
                    sent_end = True

            _pump_outbound()
            out = conn.data_to_send()
            if out:
                tls.sendall(out)

            resp_headers: dict[str, str] = {}
            resp_trailers: dict[str, str] = {}
            resp_body = bytearray()
            done = False
            while not done:
                data = tls.recv(65536)
                if not data:
                    break
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        resp_headers = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        resp_body.extend(event.data)
                        if event.data and on_data is not None:
                            on_data(event.data)
                        if event.flow_controlled_length > 0:
                            conn.acknowledge_received_data(
                                event.flow_controlled_length, event.stream_id
                            )
                    elif isinstance(event, h2.events.TrailersReceived):
                        resp_trailers = dict(event.headers)
                    elif isinstance(event, h2.events.WindowUpdated):
                        _pump_outbound()
                    elif isinstance(event, h2.events.StreamReset):
                        if reset_code_out is not None:
                            reset_code_out.append(int(event.error_code))
                        done = True
                    elif isinstance(
                        event,
                        (
                            h2.events.StreamEnded,
                            h2.events.ConnectionTerminated,
                        ),
                    ):
                        done = True
                _pump_outbound()
                out = conn.data_to_send()
                if out:
                    tls.sendall(out)
            return resp_headers, bytes(resp_body), resp_trailers
        finally:
            tls.close()
    finally:
        sock.close()


def h2_client_multi_stream_exchange(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    requests: Sequence[tuple[list[tuple[str, str]], bytes]],
) -> list[tuple[dict[str, str], bytes, dict[str, str]]]:
    """Send multiple requests over one persistent HTTP/2 CONNECT MITM tunnel."""
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        sock.sendall(
            f"CONNECT {connect_target} HTTP/1.1\r\nHost: {connect_target}\r\n\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        assert head.startswith(b"HTTP/1.1 200"), f"CONNECT rejected: {head!r}"

        ctx = ssl.create_default_context(cafile=str(ca_bundle_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["h2"])
        tls = ctx.wrap_socket(sock, server_hostname=server_hostname)
        try:
            conn = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
            )
            conn.initiate_connection()
            stream_order: list[int] = []
            headers_by_sid: dict[int, dict[str, str]] = {}
            bodies_by_sid: dict[int, bytearray] = {}
            trailers_by_sid: dict[int, dict[str, str]] = {}
            remaining: set[int] = set()
            for req_headers, req_body in requests:
                sid = conn.get_next_available_stream_id()
                stream_order.append(sid)
                remaining.add(sid)
                headers_by_sid[sid] = {}
                bodies_by_sid[sid] = bytearray()
                trailers_by_sid[sid] = {}
                conn.send_headers(sid, req_headers, end_stream=not req_body)
                if req_body:
                    conn.send_data(sid, req_body, end_stream=True)
            tls.sendall(conn.data_to_send())

            while remaining:
                data = tls.recv(65536)
                if not data:
                    break
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        headers_by_sid[event.stream_id] = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        bodies_by_sid[event.stream_id].extend(event.data)
                        if event.flow_controlled_length > 0:
                            conn.acknowledge_received_data(
                                event.flow_controlled_length, event.stream_id
                            )
                    elif isinstance(event, h2.events.TrailersReceived):
                        trailers_by_sid[event.stream_id] = dict(event.headers)
                    elif isinstance(event, (h2.events.StreamEnded, h2.events.StreamReset)):
                        remaining.discard(event.stream_id)
                    elif isinstance(event, h2.events.ConnectionTerminated):
                        remaining.clear()
                out = conn.data_to_send()
                if out:
                    tls.sendall(out)
            return [
                (headers_by_sid[sid], bytes(bodies_by_sid[sid]), trailers_by_sid[sid])
                for sid in stream_order
            ]
        finally:
            tls.close()
    finally:
        sock.close()


def h2_client_reset_and_continue(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    first_headers: list[tuple[str, str]],
    second_headers: list[tuple[str, str]],
    *,
    wait_before_reset: Callable[[], None],
) -> tuple[dict[str, str], bytes]:
    """Open stream 1, cancel it via RST_STREAM after *wait_before_reset*, then run stream 3."""
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        sock.sendall(
            f"CONNECT {connect_target} HTTP/1.1\r\nHost: {connect_target}\r\n\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        assert head.startswith(b"HTTP/1.1 200"), f"CONNECT rejected: {head!r}"

        ctx = ssl.create_default_context(cafile=str(ca_bundle_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["h2"])
        tls = ctx.wrap_socket(sock, server_hostname=server_hostname)
        try:
            conn = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
            )
            conn.initiate_connection()
            sid1 = conn.get_next_available_stream_id()
            conn.send_headers(sid1, first_headers, end_stream=True)
            tls.sendall(conn.data_to_send())

            wait_before_reset()
            conn.reset_stream(sid1, error_code=h2.errors.ErrorCodes.CANCEL)
            sid2 = conn.get_next_available_stream_id()
            conn.send_headers(sid2, second_headers, end_stream=True)
            tls.sendall(conn.data_to_send())

            resp_headers: dict[str, str] = {}
            resp_body = bytearray()
            done = False
            while not done:
                data = tls.recv(65536)
                if not data:
                    break
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived) and event.stream_id == sid2:
                        resp_headers = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        if event.stream_id == sid2:
                            resp_body.extend(event.data)
                        if event.flow_controlled_length > 0:
                            conn.acknowledge_received_data(
                                event.flow_controlled_length, event.stream_id
                            )
                    elif (
                        isinstance(event, h2.events.StreamEnded) and event.stream_id == sid2
                    ) or isinstance(event, h2.events.ConnectionTerminated):
                        done = True
                out = conn.data_to_send()
                if out:
                    tls.sendall(out)
            return resp_headers, bytes(resp_body)
        finally:
            tls.close()
    finally:
        sock.close()


def h2_client_reset_buffered_upload(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    request_headers: list[tuple[str, str]],
    payload: bytes,
) -> int:
    """Send *payload*, cancel via RST_STREAM, and return the final connection send window."""
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        sock.sendall(
            f"CONNECT {connect_target} HTTP/1.1\r\nHost: {connect_target}\r\n\r\n".encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                break
            head += chunk
        assert head.startswith(b"HTTP/1.1 200"), f"CONNECT rejected: {head!r}"

        ctx = ssl.create_default_context(cafile=str(ca_bundle_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["h2"])
        tls = ctx.wrap_socket(sock, server_hostname=server_hostname)
        try:
            tls.settimeout(2.0)
            conn = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
            )
            conn.initiate_connection()
            sid = conn.get_next_available_stream_id()
            conn.send_headers(sid, request_headers, end_stream=False)
            pos = 0
            while pos < len(payload):
                chunk_len = min(len(payload) - pos, conn.max_outbound_frame_size)
                conn.send_data(sid, payload[pos : pos + chunk_len], end_stream=False)
                pos += chunk_len
            conn.reset_stream(sid, error_code=h2.errors.ErrorCodes.CANCEL)
            tls.sendall(conn.data_to_send())

            # Drain server SETTINGS + WINDOW_UPDATE frames until connection window recovers.
            while conn.outbound_flow_control_window < 65535:
                try:
                    data = tls.recv(65536)
                except TimeoutError:
                    break
                if not data:
                    break
                conn.receive_data(data)
                out = conn.data_to_send()
                if out:
                    tls.sendall(out)
            return int(conn.outbound_flow_control_window)
        finally:
            tls.close()
    finally:
        sock.close()
