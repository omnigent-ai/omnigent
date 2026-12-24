"""Shared HTTP/2 CONNECT client and DNS stub helpers for egress tests."""

from __future__ import annotations

import contextlib
import socket
import ssl
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings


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


@contextlib.contextmanager
def _open_connect_socket(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    *,
    alpn_protocols: Sequence[str] = ("h2",),
) -> Iterator[tuple[bytes, ssl.SSLSocket | None]]:
    """Send CONNECT and wrap in TLS when accepted, yielding ``(connect_head, tls_or_none)``."""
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
            yield head, None
            return
        ctx = ssl.create_default_context(cafile=str(ca_bundle_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(list(alpn_protocols))
        tls = ctx.wrap_socket(sock, server_hostname=server_hostname)
        try:
            yield head, tls
        finally:
            tls.close()
    finally:
        sock.close()


@contextlib.contextmanager
def _open_tls_connect_tunnel(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    *,
    alpn_protocols: Sequence[str] = ("h2",),
) -> Iterator[ssl.SSLSocket]:
    """Establish a CONNECT tunnel through the local proxy and complete TLS handshake."""
    with _open_connect_socket(
        proxy_port,
        connect_target,
        server_hostname,
        ca_bundle_path,
        alpn_protocols=alpn_protocols,
    ) as (head, tls):
        assert tls is not None, f"CONNECT rejected: {head!r}"
        yield tls


def https_connect_request(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    request: bytes,
) -> bytes:
    """Send one HTTP/1.1 request over a CONNECT MITM TLS tunnel."""
    with _open_connect_socket(
        proxy_port,
        connect_target,
        server_hostname,
        ca_bundle_path,
        alpn_protocols=("http/1.1",),
    ) as (head, tls):
        if tls is None:
            return head
        tls.sendall(request)
        out = bytearray()
        while chunk := tls.recv(4096):
            out.extend(chunk)
        return bytes(out)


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
    alpn_protocols: Sequence[str] = ("h2",),
    initial_window_size: int | None = None,
    wait_before_open_window: Callable[[], None] | None = None,
    second_body_after_first_response: bytes | None = None,
) -> tuple[dict[str, str], bytes, dict[str, str]]:
    """Open an HTTP/2 CONNECT MITM tunnel and exchange one request/response stream."""
    with _open_tls_connect_tunnel(
        proxy_port,
        connect_target,
        server_hostname,
        ca_bundle_path,
        alpn_protocols=alpn_protocols,
    ) as tls:
        assert tls.selected_alpn_protocol() == "h2"
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        conn.initiate_connection()
        if initial_window_size is not None:
            conn.update_settings(
                {h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: initial_window_size}
            )
        stream_id = conn.get_next_available_stream_id()
        has_second = second_body_after_first_response is not None
        has_more = bool(request_body) or bool(request_trailers) or has_second
        conn.send_headers(stream_id, request_headers, end_stream=not has_more)
        tls.sendall(conn.data_to_send())

        pending_body = bytearray(request_body)
        pending_trailers = list(request_trailers) if request_trailers else None
        waiting_for_first_resp = has_second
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
                end_now = (
                    not pending_body and not waiting_for_first_resp and pending_trailers is None
                )
                conn.send_data(stream_id, piece, end_stream=end_now)
                if end_now:
                    sent_end = True
            if (
                not pending_body
                and not waiting_for_first_resp
                and not sent_end
                and pending_trailers is not None
            ):
                conn.send_headers(stream_id, pending_trailers, end_stream=True)
                pending_trailers = None
                sent_end = True

        _pump_outbound()
        out = conn.data_to_send()
        if out:
            tls.sendall(out)

        if wait_before_open_window is not None:
            wait_before_open_window()
            conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 65535})
            out = conn.data_to_send()
            if out:
                tls.sendall(out)

        resp_headers: dict[str, str] = {}
        resp_trailers: dict[str, str] = {}
        resp_body = bytearray()
        done = False
        stream_ended = False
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
                    if event.data and waiting_for_first_resp:
                        waiting_for_first_resp = False
                        if second_body_after_first_response:
                            pending_body.extend(second_body_after_first_response)
                        elif pending_trailers is None and not sent_end:
                            conn.end_stream(stream_id)
                            sent_end = True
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
                elif isinstance(event, h2.events.StreamEnded):
                    stream_ended = True
                    done = True
                elif isinstance(event, h2.events.ConnectionTerminated):
                    done = True
            _pump_outbound()
            out = conn.data_to_send()
            if out:
                tls.sendall(out)
        if reset_code_out is None:
            assert stream_ended, "HTTP/2 stream closed without END_STREAM"
        return resp_headers, bytes(resp_body), resp_trailers


def h2_client_multi_stream_exchange(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    requests: Sequence[tuple[list[tuple[str, str]], bytes]],
    *,
    sequential: bool = False,
    initial_window_size: int | None = None,
    reopen_window_after_headers: bool = False,
    wait_after_first_request: Callable[[], None] | None = None,
) -> list[tuple[dict[str, str], bytes, dict[str, str]]]:
    """Send multiple requests over one persistent HTTP/2 CONNECT MITM tunnel."""
    with _open_tls_connect_tunnel(
        proxy_port, connect_target, server_hostname, ca_bundle_path
    ) as tls:
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        conn.initiate_connection()
        if initial_window_size is not None:
            conn.update_settings(
                {h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: initial_window_size}
            )
        window_reopened = False
        results: list[tuple[dict[str, str], bytes, dict[str, str]]] = []
        batches: Sequence[Sequence[tuple[list[tuple[str, str]], bytes]]] = (
            [[req] for req in requests] if sequential else [requests]
        )

        def _pump_batch(pending_out: dict[int, bytearray], remaining: set[int]) -> None:
            for sid, buf in list(pending_out.items()):
                if sid not in remaining:
                    pending_out.pop(sid, None)
                    continue
                while buf:
                    try:
                        win = conn.local_flow_control_window(sid)
                    except h2.exceptions.H2Error:
                        pending_out.pop(sid, None)
                        break
                    if win <= 0:
                        break
                    n = min(len(buf), win, conn.max_outbound_frame_size)
                    piece = bytes(buf[:n])
                    del buf[:n]
                    try:
                        conn.send_data(sid, piece, end_stream=not buf)
                    except h2.exceptions.H2Error:
                        pending_out.pop(sid, None)
                        break
                if not buf:
                    pending_out.pop(sid, None)

        for batch in batches:
            stream_order: list[int] = []
            headers_by_sid: dict[int, dict[str, str]] = {}
            bodies_by_sid: dict[int, bytearray] = {}
            trailers_by_sid: dict[int, dict[str, str]] = {}
            pending_out: dict[int, bytearray] = {}
            remaining: set[int] = set()

            for idx, (req_headers, req_body) in enumerate(batch):
                if idx == 1 and wait_after_first_request is not None:
                    _pump_batch(pending_out, remaining)
                    out = conn.data_to_send()
                    if out:
                        tls.sendall(out)
                    wait_after_first_request()
                sid = conn.get_next_available_stream_id()
                stream_order.append(sid)
                remaining.add(sid)
                headers_by_sid[sid] = {}
                bodies_by_sid[sid] = bytearray()
                trailers_by_sid[sid] = {}
                conn.send_headers(sid, req_headers, end_stream=not req_body)
                if req_body:
                    pending_out[sid] = bytearray(req_body)
            _pump_batch(pending_out, remaining)
            out = conn.data_to_send()
            if out:
                tls.sendall(out)

            terminated = False
            while remaining and not terminated:
                data = tls.recv(65536)
                if not data:
                    break
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        headers_by_sid[event.stream_id] = dict(event.headers)
                        if reopen_window_after_headers and not window_reopened:
                            window_reopened = True
                            conn.update_settings(
                                {h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 65535}
                            )
                    elif isinstance(event, h2.events.DataReceived):
                        bodies_by_sid[event.stream_id].extend(event.data)
                        if event.flow_controlled_length > 0:
                            conn.acknowledge_received_data(
                                event.flow_controlled_length, event.stream_id
                            )
                    elif isinstance(event, h2.events.TrailersReceived):
                        trailers_by_sid[event.stream_id] = dict(event.headers)
                    elif isinstance(event, h2.events.WindowUpdated):
                        _pump_batch(pending_out, remaining)
                    elif isinstance(event, h2.events.StreamEnded):
                        remaining.discard(event.stream_id)
                        pending_out.pop(event.stream_id, None)
                    elif isinstance(event, h2.events.StreamReset):
                        raise AssertionError(
                            f"unexpected RST_STREAM({event.error_code}) on sid {event.stream_id}"
                        )
                    elif isinstance(event, h2.events.ConnectionTerminated):
                        terminated = True
                        break
                _pump_batch(pending_out, remaining)
                out = conn.data_to_send()
                if out:
                    tls.sendall(out)
            assert not remaining, f"streams closed without END_STREAM: {sorted(remaining)}"
            results.extend(
                (headers_by_sid[sid], bytes(bodies_by_sid[sid]), trailers_by_sid[sid])
                for sid in stream_order
            )
        return results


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
    with _open_tls_connect_tunnel(
        proxy_port, connect_target, server_hostname, ca_bundle_path
    ) as tls:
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


def h2_client_reset_buffered_upload(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    request_headers: list[tuple[str, str]],
    payload: bytes,
    *,
    wait_upstream_ready: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Cancel buffered uploads exceeding half the connection window and return (initial, final)."""
    with _open_tls_connect_tunnel(
        proxy_port, connect_target, server_hostname, ca_bundle_path
    ) as tls:
        tls.settimeout(3.0)
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        conn.initiate_connection()
        tls.sendall(conn.data_to_send())

        # Read proxy's initial SETTINGS + connection WINDOW_UPDATE to learn initial_window.
        got_settings = False
        while not got_settings or conn.outbound_flow_control_window <= 65535:
            data = tls.recv(65536)
            assert data, "connection closed before proxy initial SETTINGS"
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.RemoteSettingsChanged):
                    got_settings = True
            out = conn.data_to_send()
            if out:
                tls.sendall(out)
        initial_window = int(conn.outbound_flow_control_window)

        # Open first stream and wait for upstream zero-window SETTINGS ACK so every
        # subsequent upload is deterministically buffered by the proxy.
        first_sid = conn.get_next_available_stream_id()
        conn.send_headers(first_sid, request_headers, end_stream=False)
        tls.sendall(conn.data_to_send())
        if wait_upstream_ready is not None:
            wait_upstream_ready()

        # Cancel exactly enough buffered streams to reach half of initial_window so h2's
        # WindowManager emits a connection-level WINDOW_UPDATE restoring initial_window.
        rounds = (initial_window // 2 + len(payload) - 1) // len(payload)
        for idx in range(rounds):
            sid = first_sid if idx == 0 else conn.get_next_available_stream_id()
            if idx > 0:
                conn.send_headers(sid, request_headers, end_stream=False)
            pos = 0
            while pos < len(payload):
                chunk_len = min(len(payload) - pos, conn.max_outbound_frame_size)
                conn.send_data(sid, payload[pos : pos + chunk_len], end_stream=False)
                pos += chunk_len
            conn.reset_stream(sid, error_code=h2.errors.ErrorCodes.CANCEL)
            tls.sendall(conn.data_to_send())

        while conn.outbound_flow_control_window < initial_window:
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
        return initial_window, int(conn.outbound_flow_control_window)


def h2_client_response_credit_recovery(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    *,
    buffered_requests: Sequence[tuple[list[tuple[str, str]], bool, bool]],
    final_headers: list[tuple[str, str]],
    wait_stream_buffered: Callable[[int], None],
) -> tuple[list[bytes], bytes]:
    """Exercise upstream response credit recovery over one persistent H2 tunnel.

    Each entry in *buffered_requests* is ``(headers, end_stream, cancel_stream)``.
    With ``INITIAL_WINDOW_SIZE=0``, each stream waits for *wait_stream_buffered(idx)*
    after receiving response headers; if *cancel_stream* is True it sends
    ``RST_STREAM(CANCEL)``, otherwise it opens the window to drain the buffered
    response. Finally *final_headers* is sent on the same tunnel and its body returned.
    """
    with _open_tls_connect_tunnel(
        proxy_port, connect_target, server_hostname, ca_bundle_path
    ) as tls:
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        conn.initiate_connection()
        conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 0})
        tls.sendall(conn.data_to_send())

        drained_bodies: list[bytes] = []
        for idx, (req_headers, end_stream, cancel_stream) in enumerate(buffered_requests):
            sid = conn.get_next_available_stream_id()
            conn.send_headers(sid, req_headers, end_stream=end_stream)
            tls.sendall(conn.data_to_send())

            got_headers = False
            while not got_headers:
                data = tls.recv(65536)
                assert data, "connection closed before response headers"
                for ev in conn.receive_data(data):
                    if isinstance(ev, h2.events.ResponseReceived) and ev.stream_id == sid:
                        got_headers = True
                out = conn.data_to_send()
                if out:
                    tls.sendall(out)

            wait_stream_buffered(idx)
            if cancel_stream:
                conn.reset_stream(sid, error_code=h2.errors.ErrorCodes.CANCEL)
                tls.sendall(conn.data_to_send())
                drained_bodies.append(b"")
            else:
                conn.increment_flow_control_window(65535, stream_id=sid)
                tls.sendall(conn.data_to_send())
                body = bytearray()
                ended = False
                while not ended:
                    data = tls.recv(65536)
                    assert data, "connection closed before buffered response ended"
                    for ev in conn.receive_data(data):
                        if isinstance(ev, h2.events.DataReceived) and ev.stream_id == sid:
                            body.extend(ev.data)
                            if ev.flow_controlled_length > 0:
                                conn.acknowledge_received_data(
                                    ev.flow_controlled_length, ev.stream_id
                                )
                        elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == sid:
                            ended = True
                    out = conn.data_to_send()
                    if out:
                        tls.sendall(out)
                drained_bodies.append(bytes(body))

        conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 65535})
        final_sid = conn.get_next_available_stream_id()
        conn.send_headers(final_sid, final_headers, end_stream=True)
        tls.sendall(conn.data_to_send())

        final_body = bytearray()
        final_ended = False
        while not final_ended:
            data = tls.recv(65536)
            assert data, "connection closed before final stream ended"
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.DataReceived) and ev.stream_id == final_sid:
                    final_body.extend(ev.data)
                    if ev.flow_controlled_length > 0:
                        conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == final_sid:
                    final_ended = True
            out = conn.data_to_send()
            if out:
                tls.sendall(out)
        return drained_bodies, bytes(final_body)


def h2_client_paused_stream_non_starvation(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    *,
    stream_a_headers: list[tuple[str, str]],
    stream_b_headers: list[tuple[str, str]],
    stream_a_body: bytes = b"",
    stream_b_body: bytes = b"",
    initial_window_size: int | None = None,
    wait_a_paused: Callable[[], None],
    grant_b_receive_window: bool = False,
) -> tuple[dict[str, str], bytes, dict[str, str]]:
    """Keep stream A paused throughout while stream B transfers a nonempty body and finishes."""
    with _open_tls_connect_tunnel(
        proxy_port, connect_target, server_hostname, ca_bundle_path
    ) as tls:
        tls.settimeout(5.0)
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        conn.initiate_connection()
        if initial_window_size is not None:
            conn.update_settings(
                {h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: initial_window_size}
            )
        tls.sendall(conn.data_to_send())

        # Drain proxy's initial SETTINGS + connection WINDOW_UPDATE before sending.
        got_settings = False
        while not got_settings or conn.outbound_flow_control_window <= 65535:
            data = tls.recv(65536)
            assert data, "connection closed before proxy initial SETTINGS"
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.RemoteSettingsChanged):
                    got_settings = True
            out = conn.data_to_send()
            if out:
                tls.sendall(out)

        sid_a = conn.get_next_available_stream_id()
        conn.send_headers(sid_a, stream_a_headers, end_stream=not stream_a_body)
        if stream_a_body:
            pos = 0
            while pos < len(stream_a_body):
                chunk_len = min(len(stream_a_body) - pos, conn.max_outbound_frame_size)
                conn.send_data(sid_a, stream_a_body[pos : pos + chunk_len], end_stream=False)
                pos += chunk_len
        tls.sendall(conn.data_to_send())

        # Wait until stream A is definitively paused with 65,535 bytes buffered.
        wait_a_paused()

        sid_b = conn.get_next_available_stream_id()
        conn.send_headers(sid_b, stream_b_headers, end_stream=not stream_b_body)
        if grant_b_receive_window:
            conn.increment_flow_control_window(65535, stream_id=sid_b)
        pending_b = bytearray(stream_b_body)

        def _pump_b() -> None:
            while pending_b:
                win = conn.local_flow_control_window(sid_b)
                if win <= 0:
                    break
                n = min(len(pending_b), win, conn.max_outbound_frame_size)
                piece = bytes(pending_b[:n])
                del pending_b[:n]
                conn.send_data(sid_b, piece, end_stream=not pending_b)

        _pump_b()
        out = conn.data_to_send()
        if out:
            tls.sendall(out)

        resp_headers_b: dict[str, str] = {}
        resp_body_b = bytearray()
        resp_trailers_b: dict[str, str] = {}
        b_ended = False
        while not b_ended:
            data = tls.recv(65536)
            assert data, "connection closed before stream B completed"
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.ResponseReceived) and ev.stream_id == sid_b:
                    resp_headers_b = dict(ev.headers)
                elif isinstance(ev, h2.events.DataReceived):
                    if ev.stream_id == sid_b:
                        resp_body_b.extend(ev.data)
                        if ev.flow_controlled_length > 0:
                            conn.acknowledge_received_data(ev.flow_controlled_length, sid_b)
                elif isinstance(ev, h2.events.TrailersReceived) and ev.stream_id == sid_b:
                    resp_trailers_b = dict(ev.headers)
                elif isinstance(ev, h2.events.WindowUpdated):
                    _pump_b()
                elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == sid_b:
                    b_ended = True
            _pump_b()
            out = conn.data_to_send()
            if out:
                tls.sendall(out)
        return resp_headers_b, bytes(resp_body_b), resp_trailers_b


def h2_client_stalled_admission_liveness(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle_path: Path,
    *,
    stream_a_headers: list[tuple[str, str]],
    stream_b_headers: list[tuple[str, str]],
    wait_a_ready: Callable[[], None],
    wait_b_stalled: Callable[[], None],
    wait_a_reset_observed: Callable[[], None],
    release_b_handshake: Callable[[], None],
) -> tuple[bool, dict[str, str], bytes]:
    """Verify PING ACK and active-stream RST_STREAM succeed while stream B's dial stalls."""
    with _open_tls_connect_tunnel(
        proxy_port, connect_target, server_hostname, ca_bundle_path
    ) as tls:
        tls.settimeout(5.0)
        conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        conn.initiate_connection()
        sid_a = conn.get_next_available_stream_id()
        conn.send_headers(sid_a, stream_a_headers, end_stream=False)
        tls.sendall(conn.data_to_send())

        wait_a_ready()

        # Submit stream B, which triggers an overflow upstream dial whose TLS handshake stalls.
        sid_b = conn.get_next_available_stream_id()
        conn.send_headers(sid_b, stream_b_headers, end_stream=True)
        tls.sendall(conn.data_to_send())

        wait_b_stalled()

        # While B's TLS handshake is STILL stalled, send PING + RST_STREAM(A) and confirm
        # BOTH are processed immediately before releasing B's handshake.
        ping_payload = b"liveping"
        conn.ping(ping_payload)
        conn.reset_stream(sid_a, error_code=h2.errors.ErrorCodes.CANCEL)
        tls.sendall(conn.data_to_send())

        got_ping_ack = False
        while not got_ping_ack:
            data = tls.recv(65536)
            assert data, "connection closed before PING ACK"
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.PingAckReceived) and ev.ping_data == ping_payload:
                    got_ping_ack = True
            out = conn.data_to_send()
            if out:
                tls.sendall(out)

        wait_a_reset_observed()
        release_b_handshake()

        resp_headers_b: dict[str, str] = {}
        resp_body_b = bytearray()
        b_ended = False
        while not b_ended:
            data = tls.recv(65536)
            assert data, "connection closed before stream B completed after handshake release"
            for ev in conn.receive_data(data):
                if isinstance(ev, h2.events.ResponseReceived) and ev.stream_id == sid_b:
                    resp_headers_b = dict(ev.headers)
                elif isinstance(ev, h2.events.DataReceived) and ev.stream_id == sid_b:
                    resp_body_b.extend(ev.data)
                    if ev.flow_controlled_length > 0:
                        conn.acknowledge_received_data(ev.flow_controlled_length, sid_b)
                elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == sid_b:
                    b_ended = True
            out = conn.data_to_send()
            if out:
                tls.sendall(out)
        return got_ping_ack, resp_headers_b, bytes(resp_body_b)
