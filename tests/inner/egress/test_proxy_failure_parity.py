"""Ordinary I/O failures keep their existing response and propagation boundaries."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.inner.egress import proxy as proxy_module
from omnigent.inner.egress.grants import SandboxNetworkGrants
from omnigent.inner.egress.rules import parse_rules

_HOST = "api.example.test"
_RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


def _recording_writer(output: bytearray) -> Mock:
    writer = Mock(spec=asyncio.StreamWriter)
    writer.write.side_effect = output.extend
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    return writer


@pytest.fixture
async def failure_proxy(ca_paths, grants_enabled):
    rules = parse_rules([f"POST {_HOST}/**"])
    options = {"block_private_destinations": False}
    if grants_enabled:
        grants = SandboxNetworkGrants({(_HOST, 80), (_HOST, 443)}, max_duration=30)
        for port in (80, 443):
            snapshot = grants.inspect(_HOST, port)
            assert grants.grant(
                _HOST,
                port,
                generation=snapshot.generation,
                expected_version=snapshot.version,
                expires_at=time.monotonic() + 20,
            )
        options.update(network_grants=grants, optional_rules=rules)
    proxy = proxy_module.EgressProxy([] if grants_enabled else rules, *ca_paths[:2], **options)
    lifecycle = getattr(proxy, "_grant_lifecycle", None)
    if lifecycle is not None:
        lifecycle.start()
    try:
        yield proxy
    finally:
        if lifecycle is not None:
            lifecycle.stop()


@pytest.mark.parametrize("grants_enabled", [False, True], ids=["grants-omitted", "grants-enabled"])
@pytest.mark.parametrize("error_type", [PermissionError, OSError])
@pytest.mark.parametrize(
    "fault",
    [
        "policy",
        "destination",
        "client-body",
        "transform",
        "rewrite",
        "upstream-open",
        "upstream-write",
        "upstream-drain",
        "response-read",
        "response-after-head",
        "client-write",
        "client-drain",
        "upstream-close",
        "upstream-wait-closed",
    ],
)
async def test_http_io_failure_boundaries(failure_proxy, monkeypatch, fault, error_type):
    proxy = failure_proxy
    error = error_type("controlled I/O failure")
    output = bytearray()
    writer = _recording_writer(output)
    reader = Mock(spec=asyncio.StreamReader)
    reader.readexactly = AsyncMock(return_value=b"x")
    upstream_writer = _recording_writer(bytearray())
    upstream_reader = Mock(spec=asyncio.StreamReader)
    upstream_reader.read = AsyncMock(side_effect=[_RESPONSE, b""])
    opener = AsyncMock(return_value=(upstream_reader, upstream_writer))
    monkeypatch.setitem(proxy._handle_http.__func__.__globals__, "_open_upstream", opener)
    if fault == "policy":
        proxy._host_policy_check = Mock(side_effect=error)
    elif fault == "destination":
        monkeypatch.setattr(proxy, "_assert_destination_allowed", AsyncMock(side_effect=error))
    elif fault == "client-body":
        reader.readexactly.side_effect = error
    elif fault == "transform":
        proxy._request_body_transform = Mock(side_effect=error)
    elif fault == "rewrite":
        monkeypatch.setattr(proxy, "_rewrite_authorization_async", AsyncMock(side_effect=error))
    elif fault == "upstream-open":
        opener.side_effect = error
    elif fault == "upstream-write":
        upstream_writer.write.side_effect = error
    elif fault == "upstream-drain":
        upstream_writer.drain.side_effect = error
    elif fault == "response-read":
        upstream_reader.read.side_effect = error
    elif fault == "response-after-head":
        upstream_reader.read.side_effect = [_RESPONSE, error]
    elif fault == "client-write":
        writer.write.side_effect = error
    elif fault == "client-drain":
        writer.drain.side_effect = error
    elif fault == "upstream-close":
        upstream_writer.close.side_effect = error
    elif fault == "upstream-wait-closed":
        upstream_writer.wait_closed.side_effect = error
    handled = fault in {"policy", "upstream-open", "upstream-close", "upstream-wait-closed"} or (
        fault == "destination" and error_type is PermissionError
    )
    expected = 403 if fault == "policy" or (fault == "destination" and handled) else 502
    call = proxy._handle_http(
        writer,
        reader,
        "POST",
        f"http://{_HOST}/allowed",
        b"",
        f"Host: {_HOST}\r\nContent-Length: 1\r\n\r\n".encode(),
    )
    if handled:
        await call
        if fault.startswith("upstream-close") or fault == "upstream-wait-closed":
            assert bytes(output) == _RESPONSE
        else:
            assert bytes(output).startswith(f"HTTP/1.1 {expected}".encode())
    else:
        with pytest.raises(error_type) as raised:
            await call
        assert raised.value is error
        assert bytes(output) == (
            _RESPONSE if fault in {"response-after-head", "client-drain"} else b""
        )


@pytest.mark.parametrize("grants_enabled", [False, True], ids=["grants-omitted", "grants-enabled"])
@pytest.mark.parametrize("error_type", [PermissionError, OSError])
@pytest.mark.parametrize("fault", ["client-pause", "client-drain", "certificate", "tls-handshake"])
async def test_connect_setup_io_failure_boundaries(failure_proxy, monkeypatch, fault, error_type):
    proxy = failure_proxy
    error = error_type("controlled CONNECT I/O failure")
    output = bytearray()
    writer = _recording_writer(output)
    writer.transport = Mock(spec=asyncio.ReadTransport)
    if fault == "client-pause":
        writer.transport.pause_reading.side_effect = error
    elif fault == "client-drain":
        writer.drain.side_effect = error
    elif fault == "certificate":
        monkeypatch.setattr(proxy._cert_cache, "get_ssl_context", Mock(side_effect=error))
    else:
        monkeypatch.setattr(asyncio.get_running_loop(), "start_tls", AsyncMock(side_effect=error))
    call = proxy._handle_connect(writer, Mock(), f"{_HOST}:443", b"")
    if fault == "tls-handshake":
        await call
    else:
        with pytest.raises(error_type) as raised:
            await call
        assert raised.value is error
    assert bytes(output) == (b"" if fault == "client-pause" else proxy_module._CONNECT_RESPONSE)


@pytest.mark.parametrize("grants_enabled", [False, True], ids=["grants-omitted", "grants-enabled"])
@pytest.mark.parametrize("error_type", [PermissionError, OSError])
@pytest.mark.parametrize(
    "fault",
    [
        "handshake-hook",
        "upstream-open",
        "response-after-head",
        "post-response",
        "tls-close",
    ],
)
async def test_connect_inner_io_failure_boundaries(failure_proxy, monkeypatch, fault, error_type):
    proxy = failure_proxy
    error = error_type("controlled tunnel I/O failure")
    raw_output, tls_output = bytearray(), bytearray()
    writer = _recording_writer(raw_output)
    writer.transport = Mock(spec=asyncio.ReadTransport)
    upstream_reader = Mock(spec=asyncio.StreamReader)
    upstream_reader.read = AsyncMock(side_effect=[_RESPONSE, b""])
    opener = AsyncMock(return_value=(upstream_reader, _recording_writer(bytearray())))
    monkeypatch.setitem(proxy._handle_connect.__func__.__globals__, "_open_upstream", opener)
    tls_transport = Mock(spec=asyncio.WriteTransport)
    tls_transport.write.side_effect = tls_output.extend
    tls_transport.is_closing.return_value = False

    async def start_tls(_transport, protocol, _context, **_kwargs):
        def close():
            if not tls_transport.is_closing():
                tls_transport.is_closing.return_value = True
                protocol.connection_lost(error if fault == "tls-close" else None)

        tls_transport.close.side_effect = close
        protocol.connection_made(tls_transport)
        protocol.data_received(f"POST /allowed HTTP/1.1\r\nHost: {_HOST}\r\n\r\n".encode())
        return tls_transport

    monkeypatch.setattr(asyncio.get_running_loop(), "start_tls", start_tls)
    if fault == "handshake-hook":
        monkeypatch.setattr(proxy, "_tls_handshake_completed", Mock(side_effect=error))
    elif fault == "upstream-open":
        opener.side_effect = error
    elif fault == "response-after-head":
        upstream_reader.read.side_effect = [_RESPONSE, error]
    elif fault == "post-response":
        monkeypatch.setattr(proxy, "_tls_connection_closed", Mock(side_effect=error))
    try:
        call = proxy._handle_connect(writer, Mock(), f"{_HOST}:443", b"")
        if fault in {"handshake-hook", "post-response"}:
            with pytest.raises(error_type) as raised:
                await call
            assert raised.value is error
        else:
            await call
        assert bytes(raw_output) == proxy_module._CONNECT_RESPONSE
        if fault == "upstream-open":
            assert bytes(tls_output).startswith(b"HTTP/1.1 502")
        else:
            assert bytes(tls_output) == (b"" if fault == "handshake-hook" else _RESPONSE)
    finally:
        tls_transport.close()


@pytest.mark.parametrize("grants_enabled", [False, True], ids=["grants-omitted", "grants-enabled"])
@pytest.mark.parametrize("protocol", ["http", "connect"])
@pytest.mark.parametrize("fault", ["dns", "private-address"])
async def test_destination_failure_stays_forbidden(failure_proxy, monkeypatch, protocol, fault):
    import socket

    from tests._helpers.egress_h2 import resolve_to_ips

    proxy = failure_proxy
    proxy._block_private_destinations = True
    resolver = AsyncMock(
        side_effect=socket.gaierror("controlled DNS failure")
        if fault == "dns"
        else resolve_to_ips(["127.0.0.1"])
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    output = bytearray()
    writer = _recording_writer(output)
    if protocol == "http":
        await proxy._handle_http(writer, Mock(), "POST", f"http://{_HOST}/", b"", b"\r\n")
    else:
        await proxy._handle_connect(writer, Mock(), f"{_HOST}:443", b"")
    assert bytes(output).startswith(b"HTTP/1.1 403")


@pytest.mark.parametrize("grants_enabled", [True])
@pytest.mark.parametrize("protocol", ["http", "connect"])
async def test_only_grant_denial_is_translated_by_the_outer_wrapper(
    failure_proxy, monkeypatch, protocol
):
    from omnigent.inner.egress.grant_lifecycle import GrantAccessDenied

    proxy = failure_proxy
    monkeypatch.setattr(
        proxy, "_optional_grant_scope", Mock(side_effect=GrantAccessDenied("ended"))
    )
    output = bytearray()
    writer = _recording_writer(output)
    if protocol == "http":
        await proxy._handle_http(writer, Mock(), "POST", f"http://{_HOST}/", b"", b"\r\n")
    else:
        await proxy._handle_connect(writer, Mock(), f"{_HOST}:443", b"")
    assert bytes(output).startswith(b"HTTP/1.1 403")
