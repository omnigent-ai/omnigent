"""Host-owned optional HTTP routes with real local sockets and verified TLS."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import ssl
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from unittest.mock import AsyncMock, Mock

import h2.config
import h2.connection
import h2.events
import pytest

from omnigent.host.local_network_control import LocalNetworkControlProvider
from omnigent.host.network_control import (
    HttpNetworkDestination,
    NetworkControlLaunch,
    NetworkGrantChange,
    change_confirmed,
)
from omnigent.inner.egress import proxy as proxy_module
from omnigent.inner.egress.certs import HostCertCache
from omnigent.inner.egress.grant_lifecycle import ProxyGrantLifecycle
from omnigent.inner.egress.grants import SandboxNetworkGrants
from omnigent.inner.egress.proxy import EgressProxy
from omnigent.inner.egress.rules import parse_rules
from tests._helpers.egress_h2 import plain_http_proxy_request, resolve_to_ips

_HOST = "api.example.test"
_LOCAL_IP = "127.0.0.1"


def _approve(
    grants: SandboxNetworkGrants,
    host: str,
    port: int,
    *,
    approval_id: str = "default",
    duration: float = 30,
) -> None:
    observed = grants.inspect(host, port)
    assert grants.grant(
        host,
        port,
        generation=observed.generation,
        expected_version=observed.version,
        expires_at=time.monotonic() + duration,
        approval_id=approval_id,
    )


def _revoke(
    grants: SandboxNetworkGrants, host: str, port: int, *, approval_id: str = "default"
) -> None:
    observed = grants.inspect(host, port)
    assert grants.revoke(
        host,
        port,
        generation=observed.generation,
        expected_version=observed.version,
        approval_id=approval_id,
    )


@dataclass
class _Origin:
    port: int = 0
    received: list[str] = field(default_factory=list)
    resets: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    connections: list[asyncio.StreamWriter] = field(default_factory=list)
    closed_connections: asyncio.Queue[asyncio.StreamWriter] = field(default_factory=asyncio.Queue)
    pending: dict[str, tuple[asyncio.StreamWriter, h2.connection.H2Connection | None, int]] = (
        field(default_factory=dict)
    )

    def finish(self, path: str) -> None:
        writer, connection, stream_id = self.pending.pop(path)
        if connection is None:
            writer.write(b"b")
            writer.close()
        else:
            connection.send_data(stream_id, b"b", end_stream=True)
            writer.write(connection.data_to_send())


@asynccontextmanager
async def _local_origin(ca_paths, protocol: str) -> AsyncIterator[_Origin]:
    """Hold selected replies and observe upstream resets without external services."""
    origin = _Origin()
    tasks: set[asyncio.Task] = set()
    writers: set[asyncio.StreamWriter] = set()
    tls_context = None
    if protocol != "http":
        tls_context = HostCertCache(*ca_paths[:2]).get_ssl_context(_HOST)
        tls_context.set_alpn_protocols(["h2"] if protocol == "h2" else ["http/1.1"])

    async def serve(reader, writer):
        writers.add(writer)
        origin.connections.append(writer)
        try:
            if protocol != "h2":
                head = await reader.readuntil(b"\r\n\r\n")
                path = head.split(b" ")[1].decode()
                origin.received.append(path)
                hold = path.endswith("/hold")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n")
                writer.write(b"a" if hold else b"ok")
                await writer.drain()
                if hold:
                    origin.pending[path] = (writer, None, 0)
                    await reader.read()
                    origin.resets.put_nowait(path)
                return
            connection = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
            )
            connection.initiate_connection()
            writer.write(connection.data_to_send())
            paths: dict[int, str] = {}
            while data := await reader.read(65536):
                for event in connection.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        path = dict(event.headers)[":path"]
                        paths[event.stream_id] = path
                        origin.received.append(path)
                        hold = path.endswith("/hold")
                        connection.send_headers(event.stream_id, [(":status", "200")])
                        connection.send_data(
                            event.stream_id, b"a" if hold else b"ok", end_stream=not hold
                        )
                        if hold:
                            origin.pending[path] = (writer, connection, event.stream_id)
                    elif isinstance(event, h2.events.StreamReset):
                        origin.resets.put_nowait(paths[event.stream_id])
                writer.write(connection.data_to_send())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            writers.discard(writer)
            origin.closed_connections.put_nowait(writer)

    def connected(reader, writer):
        task = asyncio.create_task(serve(reader, writer))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    server = await asyncio.start_server(connected, _LOCAL_IP, 0, ssl=tls_context)
    origin.port = server.sockets[0].getsockname()[1]
    try:
        yield origin
    finally:
        server.close()
        await server.wait_closed()
        for writer in writers:
            writer.close()
        pending = list(tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.fixture
async def local_destination(monkeypatch):
    """Permit only the controlled loopback fixture while exercising real pinning."""
    blocked = proxy_module.is_blocked_tcp_address
    public = proxy_module.is_public_tcp_address
    local = ipaddress.ip_address(_LOCAL_IP)
    monkeypatch.setattr(
        proxy_module, "is_blocked_tcp_address", lambda ip: ip != local and blocked(ip)
    )
    monkeypatch.setattr(
        proxy_module, "is_public_tcp_address", lambda ip: ip == local or public(ip)
    )
    resolver = AsyncMock(side_effect=resolve_to_ips([_LOCAL_IP]))
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    original_open = proxy_module._open_upstream
    peers: list[tuple[str, str, int]] = []

    async def observed_open(host, connect_host, port, ssl_ctx=None):
        assert connect_host == _LOCAL_IP
        reader, writer = await original_open(host, connect_host, port, ssl_ctx)
        assert writer.get_extra_info("peername")[:2] == (connect_host, port)
        if ssl_ctx is not None:
            assert ssl_ctx.check_hostname
            assert ssl_ctx.verify_mode == ssl.CERT_REQUIRED
        peers.append((host, connect_host, port))
        return reader, writer

    monkeypatch.setattr(proxy_module, "_open_upstream", observed_open)
    return peers, resolver


@dataclass
class _Client:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    host: str
    port: int
    protocol: str
    connection: h2.connection.H2Connection | None = None
    events: list = field(default_factory=list)

    async def send(self, path: str, method: str = "GET") -> int:
        if self.connection is not None:
            stream_id = self.connection.get_next_available_stream_id()
            self.connection.send_headers(
                stream_id,
                [
                    (":method", method),
                    (":scheme", "https"),
                    (":authority", f"{self.host}:{self.port}"),
                    (":path", path),
                ],
                end_stream=True,
            )
            self.writer.write(self.connection.data_to_send())
        else:
            stream_id = 0
            target = f"http://{self.host}:{self.port}{path}" if self.protocol == "http" else path
            self.writer.write(
                f"{method} {target} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n\r\n".encode()
            )
        await self.writer.drain()
        return stream_id

    async def wait_event(self, event_type, stream_id: int):
        assert self.connection is not None
        async with asyncio.timeout(5):
            while True:
                for event in self.events:
                    if isinstance(event, event_type) and event.stream_id == stream_id:
                        return event
                data = await self.reader.read(65536)
                assert data, "proxy closed a persistent HTTP/2 client"
                events = self.connection.receive_data(data)
                self.events.extend(events)
                for event in events:
                    if isinstance(event, h2.events.DataReceived):
                        self.connection.acknowledge_received_data(
                            event.flow_controlled_length, event.stream_id
                        )
                self.writer.write(self.connection.data_to_send())
                await self.writer.drain()

    async def result(self, stream_id: int) -> int:
        if self.connection is not None:
            event = await self.wait_event(h2.events.ResponseReceived, stream_id)
            await self.wait_event(h2.events.StreamEnded, stream_id)
            return int(dict(event.headers)[":status"])
        head = await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), 5)
        await asyncio.wait_for(self.reader.read(), 5)
        return int(head.split(b" ")[1])


@asynccontextmanager
async def _client(proxy, host, port, protocol, bundle) -> AsyncIterator[_Client]:
    reader, writer = await asyncio.open_connection(_LOCAL_IP, proxy.port)
    try:
        if protocol != "http":
            writer.write(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert b"200 Connection Established" in head
            context = ssl.create_default_context(cafile=str(bundle))
            context.set_alpn_protocols(["h2"] if protocol == "h2" else ["http/1.1"])
            await writer.start_tls(context, server_hostname=host)
            assert writer.get_extra_info("ssl_object").getpeercert()["subjectAltName"] == (
                ("DNS", host),
            )
        connection = None
        if protocol == "h2":
            connection = h2.connection.H2Connection(
                config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
            )
            connection.initiate_connection()
            writer.write(connection.data_to_send())
            await writer.drain()
        yield _Client(reader, writer, host, port, protocol, connection)
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 2)


async def _proxy(stack, ca_paths, host, port, grants):
    proxy = EgressProxy(
        parse_rules([f"GET {host}:{port}/baseline/**", f"GET {host}:{port}/both/**"]),
        *ca_paths[:2],
        upstream_ca_bundle=ca_paths[2],
        network_grants=grants,
        optional_rules=parse_rules(
            [f"GET {host}:{port}/optional/**", f"GET {host}:{port}/both/**"]
        ),
    )
    await proxy.start_tcp()
    stack.push_async_callback(proxy.stop)
    return proxy


@pytest.mark.parametrize(
    "protocol,host",
    [
        ("http", _HOST),
        ("http", _LOCAL_IP),
        ("https", _HOST),
        ("https", _HOST.upper()),
        ("h2", _HOST),
    ],
)
async def test_optional_routes_are_live_and_isolated(ca_paths, local_destination, protocol, host):
    async with _local_origin(ca_paths, protocol) as origin, AsyncExitStack() as stack:
        states = [SandboxNetworkGrants({(host, origin.port)}, max_duration=60) for _ in range(2)]
        proxies = [await _proxy(stack, ca_paths, host, origin.port, state) for state in states]
        persistent = (
            [
                await stack.enter_async_context(
                    _client(proxy, host, origin.port, protocol, ca_paths[2])
                )
                for proxy in proxies
            ]
            if protocol == "h2"
            else []
        )

        async def request(index, path, method="GET"):
            if persistent:
                client = persistent[index]
                return await client.result(await client.send(path, method))
            async with _client(proxies[index], host, origin.port, protocol, ca_paths[2]) as client:
                return await client.result(await client.send(path, method))

        for index in range(2):
            assert await request(index, "/baseline/ok") == 200
            assert await request(index, "/optional/ok") == 403
        _approve(states[0], host, origin.port)
        first = states[0].inspect(host, origin.port)
        assert not states[1].grant(
            host,
            origin.port,
            generation=first.generation,
            expected_version=0,
            expires_at=time.monotonic() + 30,
        )
        assert await request(0, "/optional/ok") == 200
        assert await request(1, "/optional/ok") == 403
        for path, method in [("/optional/ok", "POST"), ("/outside", "GET")]:
            assert await request(0, path, method) == 403
        _approve(states[0], host, origin.port, approval_id="review")
        _revoke(states[0], host, origin.port)
        assert await request(0, "/optional/ok") == 200
        _revoke(states[0], host, origin.port, approval_id="review")
        assert await request(0, "/optional/ok") == 403
        assert await request(0, "/both/ok") == 200
        _approve(states[1], host, origin.port)
        assert await request(1, "/optional/ok") == 200
        states[1].close()
        assert await request(1, "/optional/ok") == 403
        assert await request(1, "/baseline/ok") == 200
        assert len(local_destination[0]) == (2 if protocol == "h2" else len(origin.received))
        if protocol != "https":
            assert local_destination[1].await_count == len(local_destination[0]) + (
                2 if protocol == "h2" else 0
            )
        assert all(peer == (host, _LOCAL_IP, origin.port) for peer in local_destination[0])


@pytest.mark.parametrize("protocol", ["http", "https", "h2", "h2-fallback"])
@pytest.mark.parametrize("ending", ["revoke", "expiry"])
async def test_last_approval_retires_only_optional_work(
    ca_paths, local_destination, protocol, ending
):
    upstream_protocol = "https" if protocol == "h2-fallback" else protocol
    client_protocol = "h2" if protocol == "h2-fallback" else protocol
    async with _local_origin(ca_paths, upstream_protocol) as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        sibling_grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        sibling = await _proxy(stack, ca_paths, _HOST, origin.port, sibling_grants)

        async def optional_status(current):
            async with _client(current, _HOST, origin.port, client_protocol, ca_paths[2]) as probe:
                return await probe.result(await probe.send("/optional/ok"))

        for current in (proxy, sibling):
            assert await optional_status(current) == 403
        _approve(grants, _HOST, origin.port)
        _approve(grants, _HOST, origin.port, approval_id="review")
        assert await optional_status(proxy) == 200
        assert await optional_status(sibling) == 403
        baseline = await stack.enter_async_context(
            _client(proxy, _HOST, origin.port, client_protocol, ca_paths[2])
        )
        optional = (
            baseline
            if client_protocol == "h2"
            else await stack.enter_async_context(
                _client(proxy, _HOST, origin.port, client_protocol, ca_paths[2])
            )
        )
        baseline_id = await baseline.send("/both/hold")
        optional_id = await optional.send("/optional/hold")
        for client, stream_id in [(baseline, baseline_id), (optional, optional_id)]:
            if client_protocol == "h2":
                assert (await client.wait_event(h2.events.DataReceived, stream_id)).data == b"a"
            else:
                assert b"200 OK" in await asyncio.wait_for(client.reader.readuntil(b"\r\n\r\n"), 5)
                assert await client.reader.readexactly(1) == b"a"
        _revoke(grants, _HOST, origin.port)
        # A completed baseline probe also gives the coalesced revoke notification a turn.
        async with _client(proxy, _HOST, origin.port, client_protocol, ca_paths[2]) as probe:
            assert await probe.result(await probe.send("/baseline/probe")) == 200
        assert origin.resets.empty()
        if ending == "revoke":
            await asyncio.to_thread(_revoke, grants, _HOST, origin.port, approval_id="review")
        else:
            _approve(grants, _HOST, origin.port, approval_id="review", duration=0.05)
            # No controller call follows this deadline update; the bound timer must retire it.
        if client_protocol == "h2":
            await optional.wait_event(h2.events.StreamReset, optional_id)
            assert not any(
                isinstance(event, h2.events.StreamReset) and event.stream_id == baseline_id
                for event in baseline.events
            )
        else:
            assert await asyncio.wait_for(optional.reader.read(), 5) == b""
        assert await asyncio.wait_for(origin.resets.get(), 5) == "/optional/hold"
        origin.finish("/both/hold")
        if client_protocol == "h2":
            await baseline.wait_event(h2.events.StreamEnded, baseline_id)
            assert await baseline.result(await baseline.send("/optional/ok")) == 403
            assert await baseline.result(await baseline.send("/baseline/ok")) == 200
        else:
            assert await asyncio.wait_for(baseline.reader.read(), 5) == b"b"
        for current in (proxy, sibling):
            assert await optional_status(current) == 403
        await asyncio.wait_for(proxy.stop(), 10)
        assert grants.inspect(_HOST, origin.port).closed
        assert not proxy._client_tasks
        assert proxy._grant_lifecycle._timer is None
        assert proxy._grant_lifecycle._notification is None
        assert not proxy._grant_lifecycle._admissions


@pytest.mark.parametrize("protocol", ["http", "h2"])
@pytest.mark.parametrize(
    "ending", ["revoke", "regrant", "notify-lost", "expiry", "replacement", "shutdown"]
)
async def test_host_control_requires_real_http_retirement(
    ca_paths, local_destination, monkeypatch, protocol, ending
):
    captured = []
    original_open = proxy_module._open_upstream

    async def capture(*args):
        result = await original_open(*args)
        captured.append(result[1])
        return result

    monkeypatch.setattr(proxy_module, "_open_upstream", capture)
    async with _local_origin(ca_paths, protocol) as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        provider = LocalNetworkControlProvider()
        launch = NetworkControlLaunch("host", "session", "runner")
        destination = HttpNetworkDestination(_HOST, origin.port)
        provider.bind(launch, http=proxy)
        initial = provider.inspect(launch, destination)
        command = NetworkGrantChange(
            launch, destination, initial.grant.generation, 0, time.monotonic() + 30
        )
        assert change_confirmed(command, provider.change(command))
        async with _client(proxy, _HOST, origin.port, protocol, ca_paths[2]) as client:
            stream_id = await client.send("/optional/hold")
            if protocol == "h2":
                assert (await client.wait_event(h2.events.DataReceived, stream_id)).data == b"a"
            else:
                assert b"200 OK" in await asyncio.wait_for(client.reader.readuntil(b"\r\n\r\n"), 3)
                assert await asyncio.wait_for(client.reader.readexactly(1), 3) == b"a"
            handlers = tuple(proxy._client_tasks)
            upstream = captured[0]
            receipt = upstream.transport.get_protocol()._get_close_waiter(upstream)
            revoke = NetworkGrantChange(launch, destination, command.generation, 1, None)
            if ending in ("revoke", "regrant", "notify-lost"):
                if ending == "notify-lost":
                    with monkeypatch.context() as patch:

                        def fail():
                            raise RuntimeError("notification response lost")

                        patch.setattr(grants, "_on_change", fail)
                        assert provider.change(revoke) is None
                        assert provider.inspect(launch, destination) is None
                    monkeypatch.setattr(
                        grants,
                        "revoke",
                        lambda *args, **kwargs: pytest.fail("retry mutated grant"),
                    )
                observed = provider.change(revoke)
                assert observed.remaining_access == "unknown"
                assert not observed.affected_traffic_stopped
                assert not change_confirmed(revoke, observed)
                if ending == "regrant":
                    regrant = NetworkGrantChange(
                        launch, destination, command.generation, 2, time.monotonic() + 30
                    )
                    assert not change_confirmed(regrant, provider.change(regrant))
            elif ending == "expiry":
                renewal = NetworkGrantChange(
                    launch, destination, command.generation, 1, time.monotonic() + 0.05
                )
                assert change_confirmed(renewal, provider.change(renewal))
            elif ending == "replacement":
                fresh = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
                replacement = await _proxy(stack, ca_paths, _HOST, origin.port, fresh)
                provider.bind(launch, http=replacement)
                assert grants.inspect(_HOST, origin.port).closed
                assert not change_confirmed(command, provider.change(command))
            else:
                await asyncio.wait_for(proxy.stop(), 3)
            if protocol == "h2" and ending == "shutdown":
                trailing = await asyncio.wait_for(client.reader.read(), 3)
                events = client.connection.receive_data(trailing)
                assert any(isinstance(event, h2.events.StreamReset) for event in events)
                assert client.reader.at_eof()
            elif protocol == "h2":
                await client.wait_event(h2.events.StreamReset, stream_id)
            else:
                assert await asyncio.wait_for(client.reader.read(), 3) == b""
            if protocol == "h2":
                assert (
                    await asyncio.wait_for(origin.closed_connections.get(), 3)
                    is origin.connections[0]
                )
                if ending != "shutdown":
                    await asyncio.wait_for(asyncio.create_task(upstream.wait_closed()), 3)
            else:
                assert await asyncio.wait_for(origin.resets.get(), 3) == "/optional/hold"
            assert not change_confirmed(command, provider.inspect(launch, destination))
        await asyncio.wait_for(asyncio.gather(*handlers, return_exceptions=True), 3)
        observed = provider.inspect(launch, destination)
        if protocol == "h2" and ending == "shutdown":
            assert not receipt.done() or receipt.cancelled() or receipt.exception() is not None
            assert observed.remaining_access == "unknown"
            assert not observed.affected_traffic_stopped
        else:
            expected_access = {"shutdown": "none", "regrant": "grant"}.get(ending, "independent")
            assert observed.remaining_access == expected_access
            assert observed.affected_traffic_stopped
        if ending in ("revoke", "notify-lost"):
            assert change_confirmed(revoke, observed)
        elif ending == "regrant":
            assert change_confirmed(regrant, observed)
        if ending != "shutdown":
            async with _client(proxy, _HOST, origin.port, protocol, ca_paths[2]) as probe:
                assert await probe.result(await probe.send("/baseline/ok")) == 200
                if protocol == "h2":
                    assert await probe.result(await probe.send("/optional/ok")) == (
                        200 if ending == "regrant" else 403
                    )


@pytest.mark.parametrize("ending", ["revoke", "expiry", "rapid-regrant"])
async def test_host_control_confirms_idle_h2_only_after_old_transport_closes(
    ca_paths, local_destination, monkeypatch, ending
):
    async with _local_origin(ca_paths, "h2") as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        provider = LocalNetworkControlProvider()
        launch = NetworkControlLaunch("host", "session", "runner")
        destination = HttpNetworkDestination(_HOST, origin.port)
        provider.bind(launch, http=proxy)
        initial = provider.inspect(launch, destination)
        grant = NetworkGrantChange(
            launch, destination, initial.grant.generation, 0, time.monotonic() + 30
        )
        assert change_confirmed(grant, provider.change(grant))
        captured = []
        original_open = proxy_module._open_upstream

        async def capture(*args):
            result = await original_open(*args)
            captured.append(result[1])
            return result

        monkeypatch.setattr(proxy_module, "_open_upstream", capture)
        baseline = await stack.enter_async_context(
            _client(proxy, _HOST, origin.port, "h2", ca_paths[2])
        )
        baseline_id = await baseline.send("/baseline/hold")
        assert (await baseline.wait_event(h2.events.DataReceived, baseline_id)).data == b"a"
        client = await stack.enter_async_context(
            _client(proxy, _HOST, origin.port, "h2", ca_paths[2])
        )
        with monkeypatch.context() as hot_path:
            hot_path.setattr(
                provider, "_inspect", lambda *args: pytest.fail("host inspection on proxy path")
            )
            assert await client.result(await client.send("/optional/ok")) == 200
        old_upstream = captured[-1]
        old_connection = origin.connections[-1]
        revoke = NetworkGrantChange(launch, destination, grant.generation, 1, None)
        if ending == "expiry":
            expiring = replace(grant, expected_version=1, expires_at=time.monotonic() + 0.05)
            assert change_confirmed(expiring, provider.change(expiring))
        else:
            assert not change_confirmed(revoke, provider.change(revoke))
            if ending == "rapid-regrant":
                renewed = replace(grant, expected_version=2, expires_at=time.monotonic() + 30)
                assert not change_confirmed(renewed, provider.change(renewed))
                assert await client.result(await client.send("/optional/ok")) == 200
                assert captured[-1] is not old_upstream
                assert not captured[-1].is_closing()
        assert await asyncio.wait_for(origin.closed_connections.get(), 3) is old_connection
        await asyncio.wait_for(asyncio.create_task(old_upstream.wait_closed()), 3)
        observed = provider.inspect(launch, destination)
        assert observed.affected_traffic_stopped
        assert "/baseline/hold" in origin.pending
        assert not baseline.writer.is_closing()
        assert not client.writer.is_closing()
        if ending == "rapid-regrant":
            assert change_confirmed(renewed, observed)
            assert observed.effective_expires_at == renewed.expires_at
        elif ending == "revoke":
            assert change_confirmed(revoke, observed)
        else:
            assert observed.grant.expires_at is None
            assert observed.observed_at >= expiring.expires_at
            assert not change_confirmed(expiring, observed)
        origin.finish("/baseline/hold")
        await baseline.wait_event(h2.events.StreamEnded, baseline_id)


@pytest.mark.parametrize("unrelated", ["baseline", "other-destination"])
async def test_host_withdrawal_ignores_unrelated_live_http_work(
    ca_paths, local_destination, monkeypatch, unrelated
):
    async with (
        _local_origin(ca_paths, "http") as origin,
        _local_origin(ca_paths, "http") as other,
        AsyncExitStack() as stack,
    ):
        grants = SandboxNetworkGrants({(_HOST, origin.port), (_HOST, other.port)}, max_duration=60)
        proxy = EgressProxy(
            parse_rules([f"GET {_HOST}:{origin.port}/baseline/**"]),
            *ca_paths[:2],
            network_grants=grants,
            optional_rules=parse_rules(
                [f"GET {_HOST}:{port}/optional/**" for port in (origin.port, other.port)]
            ),
        )
        await proxy.start_tcp()
        stack.push_async_callback(proxy.stop)
        release, retiring = asyncio.Event(), asyncio.Event()
        stack.callback(release.set)
        provider = LocalNetworkControlProvider()
        launch = NetworkControlLaunch("host", "session", "runner")
        destination = HttpNetworkDestination(_HOST, origin.port)
        provider.bind(launch, http=proxy)
        initial = provider.inspect(launch, destination)
        grant = NetworkGrantChange(
            launch, destination, initial.grant.generation, 0, time.monotonic() + 30
        )
        assert change_confirmed(grant, provider.change(grant))
        background_port = origin.port if unrelated == "baseline" else other.port
        background_path = "/baseline/hold" if unrelated == "baseline" else "/optional/hold"
        if unrelated == "other-destination":
            _approve(grants, _HOST, other.port)
        background = await stack.enter_async_context(
            _client(proxy, _HOST, background_port, "http", ca_paths[2])
        )
        await background.send(background_path)
        await asyncio.wait_for(background.reader.readuntil(b"\r\n\r\n"), 3)
        assert await asyncio.wait_for(background.reader.readexactly(1), 3) == b"a"
        background_handlers = set(proxy._client_tasks)
        original_relay = proxy._relay_response

        async def hold_retirement(*args):
            try:
                return await original_relay(*args)
            except asyncio.CancelledError:
                retiring.set()
                await asyncio.wait_for(release.wait(), 3)
                raise

        monkeypatch.setattr(proxy, "_relay_response", hold_retirement)
        async with _client(proxy, _HOST, origin.port, "http", ca_paths[2]) as affected:
            await affected.send("/optional/hold")
            await asyncio.wait_for(affected.reader.readuntil(b"\r\n\r\n"), 3)
            assert await asyncio.wait_for(affected.reader.readexactly(1), 3) == b"a"
            affected_handlers = set(proxy._client_tasks) - background_handlers
            assert len(affected_handlers) == 1
            revoke = NetworkGrantChange(launch, destination, grant.generation, 1, None)
            assert not change_confirmed(revoke, provider.change(revoke))
            await asyncio.wait_for(retiring.wait(), 3)
            assert origin.resets.empty()
            assert not change_confirmed(revoke, provider.inspect(launch, destination))
            release.set()
            assert await asyncio.wait_for(affected.reader.read(), 3) == b""
            assert await asyncio.wait_for(origin.resets.get(), 3) == "/optional/hold"
            await asyncio.wait_for(asyncio.gather(*affected_handlers, return_exceptions=True), 3)
            assert all(not task.done() for task in background_handlers)
            assert background_path in (origin if unrelated == "baseline" else other).pending
            assert change_confirmed(revoke, provider.inspect(launch, destination))
        (origin if unrelated == "baseline" else other).finish(background_path)
        assert await asyncio.wait_for(background.reader.read(), 3) == b"b"


async def test_host_control_preserves_http_approval_deadlines(ca_paths):
    host, port = _HOST, 8443
    async with AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(host, port)}, max_duration=60)
        proxy = await _proxy(stack, ca_paths, host, port, grants)
        provider = LocalNetworkControlProvider()
        launch = NetworkControlLaunch("host", "session", "runner")
        destination = HttpNetworkDestination(host, port)
        provider.bind(launch, http=proxy)
        initial = provider.inspect(launch, destination)
        first = NetworkGrantChange(
            launch, destination, initial.grant.generation, 0, time.monotonic() + 10
        )
        assert change_confirmed(first, provider.change(first))
        other_deadline = time.monotonic() + 20
        assert grants.grant(
            host,
            port,
            generation=first.generation,
            expected_version=1,
            expires_at=other_deadline,
            approval_id="review",
        )
        revoke = NetworkGrantChange(launch, destination, first.generation, 2, None)
        observed = provider.change(revoke)
        assert observed.remaining_access == "grant"
        assert observed.grant.expires_at == observed.effective_expires_at == other_deadline
        assert not change_confirmed(revoke, observed)
        assert not change_confirmed(first, observed)
        assert grants.allows(host, port)


@pytest.mark.parametrize("protocol", ["http", "https", "h2"])
@pytest.mark.parametrize("pause_at", ["destination", "before-dial", "connected"])
async def test_revocation_blocks_a_racing_open_even_after_regrant(
    ca_paths, local_destination, monkeypatch, protocol, pause_at
):
    from omnigent.inner.credential_proxy import CredentialRewriteRule

    async with _local_origin(ca_paths, protocol) as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        _approve(grants, _HOST, origin.port)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        entered, release = asyncio.Event(), asyncio.Event()
        if pause_at == "destination":
            original = proxy._assert_destination_allowed
            checked = 0

            async def delayed(*args):
                nonlocal checked
                result = await original(*args)
                checked += 1
                if protocol != "http" and checked == 1:
                    return result
                entered.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()
                return result

            monkeypatch.setattr(proxy, "_assert_destination_allowed", delayed)
        elif pause_at == "before-dial":
            proxy._cred_by_host[_HOST] = CredentialRewriteRule(
                host=_HOST, scheme="bearer", real_secret="test-token"
            )
            original = proxy._rewrite_authorization_async

            async def delayed(**kwargs):
                entered.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()
                return await original(**kwargs)

            monkeypatch.setattr(proxy, "_rewrite_authorization_async", delayed)
        else:
            original = proxy_module._open_upstream

            async def delayed(*args, **kwargs):
                result = await original(*args, **kwargs)
                entered.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()
                return result

            monkeypatch.setattr(proxy_module, "_open_upstream", delayed)
        async with _client(proxy, _HOST, origin.port, protocol, ca_paths[2]) as client:
            stream_id = await client.send("/optional/ok")
            await asyncio.wait_for(entered.wait(), 5)
            _revoke(grants, _HOST, origin.port)
            _approve(grants, _HOST, origin.port)
            release.set()
            if protocol == "h2":
                await client.wait_event(h2.events.StreamReset, stream_id)
                assert await client.result(await client.send("/baseline/ok")) == 200
            else:
                result = await asyncio.wait_for(client.reader.read(), 5)
                assert b"200 OK" not in result
            assert "/optional/ok" not in origin.received
            assert len(local_destination[0]) == (
                int(pause_at == "connected") + int(protocol == "h2")
            )


@pytest.mark.parametrize("protocol", ["http", "connect"])
@pytest.mark.parametrize("host", [_HOST.upper(), _HOST + ".", "[::ffff:127.0.0.1]"])
async def test_optional_host_spelling_preserves_existing_restrictions(
    ca_paths, monkeypatch, protocol, host
):
    cert, key, _ = ca_paths
    grants = SandboxNetworkGrants(
        {(_HOST, 80), ("127.0.0.1", 80), ("::ffff:127.0.0.1", 80)}, max_duration=60
    )
    for destination in [_HOST, "127.0.0.1", "::ffff:127.0.0.1"]:
        _approve(grants, destination, 80)
    proxy = EgressProxy(
        [],
        cert,
        key,
        network_grants=grants,
        optional_rules=parse_rules(
            [f"GET {('127.0.0.1' if host.startswith('[') else host)}:80/allowed"]
        ),
    )
    resolver = AsyncMock(side_effect=PermissionError("controlled stop before opening a socket"))
    monkeypatch.setattr(proxy, "_assert_destination_allowed", resolver)
    opener = AsyncMock(side_effect=AssertionError("must not dial"))
    monkeypatch.setattr(proxy_module, "_open_upstream", opener)
    await proxy.start_tcp()
    try:
        line = f"GET http://{host}:80/allowed" if protocol == "http" else f"CONNECT {host}:80"
        response = await asyncio.to_thread(
            plain_http_proxy_request,
            proxy.port,
            f"{line} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode(),
        )
        assert b"403 Forbidden" in response
        assert resolver.await_count == int(host == _HOST.upper())
        opener.assert_not_awaited()
    finally:
        await proxy.stop()


async def test_grant_ownership_bounds_and_absent_option(ca_paths, monkeypatch):
    cert, key, _ = ca_paths
    state = SandboxNetworkGrants({(_HOST, 80)}, max_duration=60)
    optional_rules = parse_rules([f"GET {_HOST}:80/optional/**"])
    proxy = EgressProxy([], cert, key, network_grants=state, optional_rules=optional_rules)
    optional_rules.clear()
    assert len(proxy._optional_rules) == 1
    with pytest.raises(ValueError, match="bound"):
        EgressProxy([], cert, key, network_grants=state)
    with pytest.raises(ValueError, match="require"):
        EgressProxy([], cert, key, optional_rules=[])
    with pytest.raises(ValueError, match="256"):
        EgressProxy(
            [], cert, key, network_grants=state, optional_rules=proxy._optional_rules * 257
        )
    await proxy.start_tcp()
    assert proxy._grant_lifecycle._timer is None
    await proxy.stop()
    await proxy.stop()
    with pytest.raises(ValueError, match="bound or closed"):
        EgressProxy([], cert, key, network_grants=state)
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        await proxy.start_tcp()
    lifecycle_constructor = Mock(
        side_effect=AssertionError("absent option created lifecycle work")
    )
    monkeypatch.setattr(proxy_module, "ProxyGrantLifecycle", lifecycle_constructor)
    default = EgressProxy([], cert, key)
    await default.start_tcp()
    assert default._grant_lifecycle is None
    assert default._grant_scopes is None
    await default.stop()
    lifecycle_constructor.assert_not_called()


async def test_admission_is_bounded_and_a_revoked_interval_cannot_be_reused(monkeypatch):
    from omnigent.inner.egress import grant_lifecycle

    state = SandboxNetworkGrants({(_HOST, 80)}, max_duration=60)
    lifecycle = ProxyGrantLifecycle(state)
    _approve(state, _HOST, 80)
    with pytest.raises(PermissionError):
        lifecycle.admit(_HOST, 80, Mock())
    lifecycle.start()
    monkeypatch.setattr(grant_lifecycle, "_MAX_ACTIVE_REQUESTS", 2)
    retired = Mock()
    first = lifecycle.admit(_HOST, 80, retired)
    second = lifecycle.admit(_HOST, 80, retired)
    with pytest.raises(PermissionError, match="unavailable"):
        lifecycle.admit(_HOST, 80, Mock())
    _approve(state, _HOST, 80, approval_id="overlap")
    _revoke(state, _HOST, 80)
    first.require_active()
    _revoke(state, _HOST, 80, approval_id="overlap")
    _approve(state, _HOST, 80)
    with pytest.raises(PermissionError, match="ended"):
        first.require_active()
    lifecycle.stop()
    assert retired.call_count == 2
    assert lifecycle._timer is None
    assert lifecycle._notification is None
    second.close()


@pytest.mark.parametrize("upstream_protocol", ["h2", "https"])
async def test_revocation_discards_buffered_optional_h2_responses(
    ca_paths, local_destination, upstream_protocol
):
    import h2.settings

    async with _local_origin(ca_paths, upstream_protocol) as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        _approve(grants, _HOST, origin.port)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        async with _client(proxy, _HOST, origin.port, "h2", ca_paths[2]) as client:
            client.connection.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 0})
            stream_id = await client.send("/optional/ok")
            await client.wait_event(h2.events.ResponseReceived, stream_id)
            _revoke(grants, _HOST, origin.port)
            _approve(grants, _HOST, origin.port)
            await client.wait_event(h2.events.StreamReset, stream_id)
            assert not any(
                isinstance(event, h2.events.DataReceived) and event.stream_id == stream_id
                for event in client.events
            )
            client.connection.update_settings(
                {h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 65535}
            )
            assert await client.result(await client.send("/baseline/ok")) == 200


@pytest.mark.parametrize("protocol", ["http", "https", "h2"])
async def test_stop_closes_active_optional_work(ca_paths, local_destination, protocol):
    async with _local_origin(ca_paths, protocol) as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        _approve(grants, _HOST, origin.port)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        async with _client(proxy, _HOST, origin.port, protocol, ca_paths[2]) as client:
            stream_id = await client.send("/optional/hold")
            if protocol == "h2":
                await client.wait_event(h2.events.DataReceived, stream_id)
            else:
                await asyncio.wait_for(client.reader.readuntil(b"\r\n\r\n"), 5)
                assert await client.reader.readexactly(1) == b"a"
            await asyncio.wait_for(proxy.stop(), 10)
            await asyncio.wait_for(client.reader.read(), 5)
            assert grants.inspect(_HOST, origin.port).closed
            assert not proxy._client_tasks
            assert not proxy._grant_scopes
            assert not proxy._grant_lifecycle._admissions
            assert proxy._grant_lifecycle._timer is None
            assert proxy._grant_lifecycle._notification is None


async def test_optional_grants_keep_upstream_certificate_verification(ca_paths, local_destination):
    host = "other.example.test"
    async with _local_origin(ca_paths, "https") as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(host, origin.port)}, max_duration=60)
        _approve(grants, host, origin.port)
        proxy = await _proxy(stack, ca_paths, host, origin.port, grants)
        async with _client(proxy, host, origin.port, "https", ca_paths[2]) as client:
            assert await client.result(await client.send("/optional/ok")) == 502
        assert not origin.received


async def test_literal_ip_tls_keeps_existing_certificate_restriction(ca_paths, local_destination):
    async with _local_origin(ca_paths, "https") as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_LOCAL_IP, origin.port)}, max_duration=60)
        _approve(grants, _LOCAL_IP, origin.port)
        proxy = await _proxy(stack, ca_paths, _LOCAL_IP, origin.port, grants)
        with pytest.raises(ssl.SSLCertVerificationError, match="IP address mismatch"):
            async with _client(proxy, _LOCAL_IP, origin.port, "https", ca_paths[2]):
                pytest.fail("literal IP TLS unexpectedly passed hostname verification")
        assert not origin.received


async def test_racing_connect_is_denied_before_tls(ca_paths, local_destination, monkeypatch):
    grants = SandboxNetworkGrants({(_HOST, 443)}, max_duration=60)
    _approve(grants, _HOST, 443)
    proxy = EgressProxy(
        [],
        *ca_paths[:2],
        network_grants=grants,
        optional_rules=parse_rules([f"GET {_HOST}:443/optional/**"]),
    )
    original = proxy._assert_destination_allowed
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        result = await original(*args)
        entered.set()
        with contextlib.suppress(asyncio.CancelledError):
            await release.wait()
        return result

    cert_context = Mock(wraps=proxy._cert_cache.get_ssl_context)
    monkeypatch.setattr(proxy._cert_cache, "get_ssl_context", cert_context)
    monkeypatch.setattr(proxy, "_assert_destination_allowed", delayed)
    await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection(_LOCAL_IP, proxy.port)
        try:
            writer.write(f"CONNECT {_HOST.upper()}:443 HTTP/1.1\r\n\r\n".encode())
            await writer.drain()
            await asyncio.wait_for(entered.wait(), 5)
            _revoke(grants, _HOST, 443)
            _approve(grants, _HOST, 443)
            release.set()
            assert b"200" not in await asyncio.wait_for(reader.read(), 5)
            cert_context.assert_not_called()
            assert not local_destination[0]
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await proxy.stop()


@pytest.mark.parametrize("enabled", [False, True])
async def test_pre_entry_writer_cleanup_requires_grants(ca_paths, monkeypatch, enabled):
    grants = SandboxNetworkGrants(set(), max_duration=30) if enabled else None
    proxy = EgressProxy([], *ca_paths[:2], network_grants=grants)
    handle = AsyncMock(side_effect=AssertionError("handler must not start"))
    monkeypatch.setattr(proxy, "_handle_client", handle)
    writer = Mock(spec=asyncio.StreamWriter)
    writer.is_closing.return_value = False
    proxy._client_connected(asyncio.StreamReader(), writer)
    task = next(iter(proxy._client_tasks))
    await proxy.stop()
    assert task.cancelled()
    handle.assert_not_awaited()
    assert writer.close.call_count == int(enabled)
    assert writer.is_closing.call_count == int(enabled)
    assert not proxy._client_tasks


@pytest.mark.parametrize("enabled", [False, True])
async def test_listener_wait_order_requires_grants(ca_paths, enabled):
    grants = SandboxNetworkGrants(set(), max_duration=30) if enabled else None
    proxy = EgressProxy([], *ca_paths[:2], network_grants=grants)
    order = []
    entered = asyncio.Event()

    async def handler():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            order.append("handler finished")

    async def wait_closed():
        order.append("listener closed")

    server = Mock(spec=asyncio.AbstractServer)
    server.close.side_effect = lambda: order.append("listener closing")
    server.wait_closed = AsyncMock(side_effect=wait_closed)
    proxy._servers.append(server)
    task = asyncio.create_task(handler())
    proxy._client_tasks.add(task)
    await entered.wait()
    await proxy.stop()
    assert order == [
        "listener closing",
        *(
            ["handler finished", "listener closed"]
            if enabled
            else ["listener closed", "handler finished"]
        ),
    ]


@pytest.mark.parametrize("ending", ["revoke", "expiry", "fast-regrant"])
async def test_idle_optional_h2_upstream_is_withdrawn_and_reopened(
    ca_paths, local_destination, ending
):
    async with (
        _local_origin(ca_paths, "h2") as origin,
        _local_origin(ca_paths, "h2") as unrelated_origin,
        AsyncExitStack() as stack,
    ):
        grants = SandboxNetworkGrants(
            {(_HOST, origin.port), (_HOST, unrelated_origin.port)}, max_duration=60
        )
        other_grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        _approve(grants, _HOST, origin.port)
        _approve(grants, _HOST, origin.port, approval_id="review")
        _approve(grants, _HOST, unrelated_origin.port)
        _approve(other_grants, _HOST, origin.port)
        proxy = EgressProxy(
            parse_rules([f"GET {_HOST}:{origin.port}/baseline/**"]),
            *ca_paths[:2],
            upstream_ca_bundle=ca_paths[2],
            network_grants=grants,
            optional_rules=parse_rules(
                [
                    f"GET {_HOST}:{port}/optional/**"
                    for port in (origin.port, unrelated_origin.port)
                ]
            ),
        )
        await proxy.start_tcp()
        stack.push_async_callback(proxy.stop)
        other_proxy = await _proxy(stack, ca_paths, _HOST, origin.port, other_grants)
        client = await stack.enter_async_context(
            _client(proxy, _HOST, origin.port, "h2", ca_paths[2])
        )
        unrelated = await stack.enter_async_context(
            _client(proxy, _HOST, unrelated_origin.port, "h2", ca_paths[2])
        )
        other_client = await stack.enter_async_context(
            _client(other_proxy, _HOST, origin.port, "h2", ca_paths[2])
        )
        for current in (client, unrelated, other_client):
            assert await current.result(await current.send("/optional/ok")) == 200
        owned_connection, other_connection = origin.connections
        _revoke(grants, _HOST, origin.port)
        assert await client.result(await client.send("/optional/ok")) == 200
        assert len(origin.connections) == 2
        assert origin.closed_connections.empty()
        if ending == "expiry":
            _approve(grants, _HOST, origin.port, approval_id="review", duration=0.05)
        else:
            _revoke(grants, _HOST, origin.port, approval_id="review")
        if ending == "fast-regrant":
            # Coalesce withdrawal and restoration before the loop can run a notification.
            _approve(grants, _HOST, origin.port, approval_id="review")
            assert await client.result(await client.send("/optional/ok")) == 200
            assert len(origin.connections) == 3
        assert await asyncio.wait_for(origin.closed_connections.get(), 5) is owned_connection
        for current in (unrelated, other_client):
            assert await current.result(await current.send("/optional/ok")) == 200
        assert not other_connection.is_closing()
        assert len(unrelated_origin.connections) == 1
        assert unrelated_origin.closed_connections.empty()
        assert origin.closed_connections.empty()
        if ending != "fast-regrant":
            _approve(grants, _HOST, origin.port, approval_id="review")
            assert await client.result(await client.send("/optional/ok")) == 200
        assert len(origin.connections) == 3
        assert origin.connections[-1] is not owned_connection


@pytest.mark.parametrize("first_path", ["/baseline/ok", "/optional/ok"])
async def test_baseline_use_preserves_shared_h2_upstream_after_withdrawal(
    ca_paths, local_destination, monkeypatch, first_path
):
    captured = []
    original_open = proxy_module._open_upstream

    async def capture(*args):
        result = await original_open(*args)
        captured.append(result[1])
        return result

    monkeypatch.setattr(proxy_module, "_open_upstream", capture)
    async with _local_origin(ca_paths, "h2") as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        _approve(grants, _HOST, origin.port)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        provider = LocalNetworkControlProvider()
        launch = NetworkControlLaunch("host", "session", "runner")
        destination = HttpNetworkDestination(_HOST, origin.port)
        provider.bind(launch, http=proxy)
        initial = provider.inspect(launch, destination)
        revoke = NetworkGrantChange(launch, destination, initial.grant.generation, 1, None)
        async with _client(proxy, _HOST, origin.port, "h2", ca_paths[2]) as client:
            for path in [first_path, "/optional/ok", "/baseline/ok"]:
                assert await client.result(await client.send(path)) == 200
            assert not change_confirmed(revoke, provider.change(revoke))
            assert await client.result(await client.send("/optional/ok")) == 403
            assert await client.result(await client.send("/baseline/ok")) == 200
            assert len(origin.connections) == 1
            assert origin.closed_connections.empty()
            observed = provider.inspect(launch, destination)
            assert observed.remaining_access == "unknown"
            assert not observed.affected_traffic_stopped
            assert not change_confirmed(revoke, observed)
            upstream = captured[0]
            receipt = upstream.transport.get_protocol()._get_close_waiter(upstream)
            for epoch in range(1, 64):
                command = NetworkGrantChange(
                    launch,
                    destination,
                    initial.grant.generation,
                    observed.grant.version,
                    time.monotonic() + 30,
                )
                assert not change_confirmed(command, provider.change(command))
                assert await client.result(await client.send("/optional/ok")) == 200
                revoke = NetworkGrantChange(
                    launch, destination, command.generation, command.expected_version + 1, None
                )
                assert not change_confirmed(revoke, provider.change(revoke))
                assert await client.result(await client.send("/baseline/ok")) == 200
                observed = provider.inspect(launch, destination)
                assert observed.remaining_access == "unknown"
                assert not observed.affected_traffic_stopped
                pending = proxy._grant_traffic._pending[(_HOST, origin.port)]
                assert pending[receipt].earliest_epoch == 0
                for tracked in pending:
                    callbacks = tracked._callbacks or []
                    assert (
                        sum(
                            "ProxyGrantTraffic._track.<locals>.completed" in callback.__qualname__
                            for callback, _ in callbacks
                        )
                        <= 1
                    )
                assert len(captured) == len(origin.connections) == 1
                assert not receipt.done()
            completed = asyncio.Event()
            receipt.add_done_callback(lambda _: completed.set())
        await asyncio.wait_for(completed.wait(), 3)
        assert not receipt.cancelled() and receipt.exception() is None
        assert change_confirmed(revoke, provider.inspect(launch, destination))


async def test_baseline_cannot_adopt_an_idle_h2_transport_across_withdrawal(
    ca_paths, local_destination, monkeypatch
):
    async with _local_origin(ca_paths, "h2") as origin, AsyncExitStack() as stack:
        grants = SandboxNetworkGrants({(_HOST, origin.port)}, max_duration=60)
        _approve(grants, _HOST, origin.port)
        proxy = await _proxy(stack, ca_paths, _HOST, origin.port, grants)
        async with _client(proxy, _HOST, origin.port, "h2", ca_paths[2]) as client:
            assert await client.result(await client.send("/optional/ok")) == 200
            original_connection = origin.connections[0]
            # Delay notification delivery so pool reuse must validate continuity itself.
            monkeypatch.setattr(grants, "_on_change", lambda: None)
            _revoke(grants, _HOST, origin.port)
            _approve(grants, _HOST, origin.port)
            assert await client.result(await client.send("/baseline/ok")) == 200
            assert len(origin.connections) == 2
            assert (
                await asyncio.wait_for(origin.closed_connections.get(), 5) is original_connection
            )
