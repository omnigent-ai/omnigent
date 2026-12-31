"""Parent-owned TCP broker for one sandbox's named destination grants."""

from __future__ import annotations

import contextlib
import errno
import hmac
import ipaddress
import json
import logging
import os
import secrets
import selectors
import shlex
import socket
import socketserver
import struct
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import tcp_egress_wire
from .datamodel import TcpEgressLoopbackBinding, TcpEgressRoute
from .egress.grants import GrantEnforcementStatus, SandboxNetworkGrants
from .sandbox import cleanup_private_tmpdir, create_private_tmpdir
from .tcp_egress_policy import (
    is_blocked_tcp_address,
    is_public_tcp_address,
    normalize_tcp_egress,
)
from .tcp_egress_wire import read_exact as _read_exact
from .tcp_egress_wire import read_frame as _read_frame
from .tcp_egress_wire import write_frame as _write_frame

if TYPE_CHECKING:
    from .sandbox import SandboxPolicy

logger = logging.getLogger(__name__)

_SOCKET_NAME = ".tcp-egress.sock"
_MAX_REQUEST = tcp_egress_wire.HANDSHAKE_MAX_REQUEST
_HANDSHAKE_SECONDS = 10
_MAX_CONNECTIONS = 8
_MAX_BYTES = 2 * 1024 * 1024 * 1024
_SESSION_SECONDS = 1800
_IDLE_SECONDS = 300
_MAX_FRAME = tcp_egress_wire.MAX_FRAME
_DNS_SLOTS = threading.BoundedSemaphore(16)
_MIN_UNPRIVILEGED_PORT = 1024
_RESERVED_LOOPBACK_HOSTS = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
)
_LOOPBACK_POOL = ipaddress.IPv4Network("127.254.0.0/16")
_DEFAULT_ETC_HOSTS = Path("/etc/hosts")
_HOSTS_HEADER = "# omnigent tcp_egress loopback redirects"


class TcpEgressDenied(ValueError):
    """The request exceeds this sandbox's TCP route grants."""


@dataclass
class _PolicyStream:
    route: TcpEgressRoute
    sockets: set[socket.socket]
    denied: bool = False


def resolve_pinned_addresses(route: TcpEgressRoute) -> tuple[str, ...]:
    """Validate every address returned for the exact host before dialing any."""
    if not _DNS_SLOTS.acquire(blocking=False):
        raise TcpEgressDenied("TCP egress DNS resolver is busy")
    try:
        try:
            answers = socket.getaddrinfo(route.host, route.port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise TcpEgressDenied("TCP egress destination could not be resolved") from exc
    finally:
        _DNS_SLOTS.release()
    networks = tuple(ipaddress.ip_network(value) for value in route.allowed_cidrs)
    addresses: list[str] = []
    for family, _, _, _, sockaddr in answers:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        address = ipaddress.ip_address(cast(str, sockaddr[0]).split("%")[0])
        if is_blocked_tcp_address(address):
            raise TcpEgressDenied("TCP egress destination resolved to a blocked address")
        if networks:
            allowed = any(address in network for network in networks)
        else:
            allowed = is_public_tcp_address(address)
        if not allowed:
            raise TcpEgressDenied("TCP egress destination resolved outside allowed addresses")
        if str(address) not in addresses:
            addresses.append(str(address))
    if not addresses:
        raise TcpEgressDenied("TCP egress destination has no usable address")
    return tuple(addresses)


class _BoundedTcpServer(socketserver.ThreadingMixIn):
    daemon_threads = True
    broker: TcpEgressBroker

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.broker._slots.acquire(blocking=False):
            deadline = time.monotonic() + 0.25
            with contextlib.suppress(OSError, TcpEgressDenied, ValueError):
                length = struct.unpack("!I", _read_exact(request, 4, deadline=deadline))[0]
                if 1 <= length <= _MAX_REQUEST:
                    _read_exact(request, length, deadline=deadline)
            request.settimeout(0.25)
            with contextlib.suppress(OSError):
                request.sendall(b"\x01TCP egress connection limit reached")
            with contextlib.suppress(OSError):
                request.shutdown(socket.SHUT_WR)
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.broker._slots.release()
            raise


if sys.platform == "win32":

    class _TcpServer(_BoundedTcpServer, socketserver.TCPServer):
        pass

else:

    class _TcpServer(_BoundedTcpServer, socketserver.UnixStreamServer):
        pass


class _TcpHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        broker = cast(_TcpServer, self.server).broker
        client = cast(socket.socket, self.request)
        with broker._condition:
            if broker._closed:
                broker._slots.release()
                return
            broker._connections.add(client)
        route_name = "unknown"
        transferred = [0]
        accepted = False
        stream = None
        try:
            deadline = time.monotonic() + _HANDSHAKE_SECONDS
            length = struct.unpack("!I", _read_exact(client, 4, deadline=deadline))[0]
            if not 1 <= length <= _MAX_REQUEST:
                raise TcpEgressDenied("TCP egress request size is invalid")
            request = json.loads(_read_exact(client, length, deadline=deadline))
            if not isinstance(request, dict) or set(request) != {"token", "route"}:
                raise TcpEgressDenied("TCP egress request must name only one route")
            token = request.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(
                token.encode(), broker.token.encode()
            ):
                raise TcpEgressDenied("TCP egress capability is invalid")
            requested_route = request.get("route")
            if not isinstance(requested_route, str) or requested_route not in broker.routes:
                raise TcpEgressDenied("TCP egress route is not allowed")
            route_name = requested_route
            route = broker.routes[route_name]
            if broker._policy_streams is not None:
                with broker._condition:
                    stream = _PolicyStream(route, {client})
                    broker._require_stream_access(stream)
                    broker._policy_streams[client] = stream
            upstream = broker._connect_route(route, stream=stream)
            with upstream:
                try:
                    if stream is None:
                        client.sendall(b"\x00")
                    else:
                        with broker._condition:
                            broker._require_stream_access(stream)
                            client.sendall(b"\x00")
                    accepted = True
                    client.settimeout(10)
                    upstream.settimeout(10)
                    broker._relay(client, upstream, transferred)
                    _write_frame(client, b"X", struct.pack("!i", 0))
                finally:
                    with broker._condition:
                        broker._connections.discard(upstream)
                        broker._condition.notify_all()
        except (TcpEgressDenied, ValueError) as exc:
            decision = "terminated" if accepted else "denied"
            logger.info("TCP egress route %s %s: %s", route_name, decision, exc)
            with contextlib.suppress(OSError):
                if accepted:
                    _write_frame(client, b"D", str(exc).encode()[:1024])
                else:
                    client.sendall(b"\x01" + str(exc).encode()[:1024])
        except OSError as exc:
            expected = isinstance(exc, (TimeoutError, ConnectionRefusedError))
            logger.log(
                logging.INFO if expected else logging.ERROR,
                "TCP egress connection failed for route %s: %s",
                route_name,
                exc,
                exc_info=not expected,
            )
            with contextlib.suppress(OSError):
                if accepted:
                    _write_frame(client, b"D", b"TCP egress connection failed")
                else:
                    client.sendall(b"\x01TCP egress connection failed")
        finally:
            logger.info("TCP egress route %s closed after %s bytes", route_name, transferred[0])
            broker._slots.release()
            with broker._condition:
                broker._connections.discard(client)
                if stream is not None:
                    assert broker._policy_streams is not None
                    broker._policy_streams.pop(client, None)
                broker._condition.notify_all()


class TcpEgressBroker:
    """Per-sandbox authenticated Unix-socket broker for opaque TCP streams.

    Optional ``destination_allowed`` narrows the static routes using their exact
    normalized host and port, before DNS and pinned dialing. Supply a live effective
    decision, including any baseline access (for example, baseline OR grants.allows).
    It must be fast, thread-safe, nonblocking and must not re-enter this broker;
    exceptions and non-True results deny access. It runs under the broker lock.

    After updating policy, the trusted owner calls ``policy_changed`` to interrupt
    affected opens and streams immediately. The existing server loop also checks
    active streams on its 50 ms serve loop, so idle expiry needs no controller update. Without
    the option there is no policy tracking, callback, timer or extra task.

    Optional ``network_grants`` owns that predicate and its update notification.
    It requires distinct host/port pairs; ``baseline_routes`` names static routes
    whose access remains independent of approvals. No production caller opts in.
    """

    def __init__(
        self,
        routes: Sequence[TcpEgressRoute],
        socket_path: Path,
        *,
        destination_allowed: Callable[[str, int], bool] | None = None,
        network_grants: SandboxNetworkGrants | None = None,
        baseline_routes: frozenset[str] = frozenset(),
    ) -> None:
        if sys.platform == "win32":
            raise TcpEgressDenied("TCP egress requires a Unix sandbox backend")
        if destination_allowed is not None and not callable(destination_allowed):
            raise ValueError("destination_allowed must be callable")
        self.routes = {route.name: route for route in normalize_tcp_egress(routes)}
        if baseline_routes and network_grants is None:
            raise ValueError("baseline routes require owned network grants")
        if network_grants is not None and destination_allowed is not None:
            raise ValueError("owned grants and a custom destination policy are mutually exclusive")
        self.network_grants = network_grants
        self._baseline_destinations: frozenset[tuple[str, int]] = frozenset()
        if network_grants is not None:
            destinations = {(route.host, route.port) for route in self.routes.values()}
            if len(destinations) != len(self.routes):
                raise ValueError("owned grants require distinct TCP host and port pairs")
            if not baseline_routes <= self.routes.keys():
                raise ValueError("baseline routes must belong to the static route set")
            for host, port in destinations:
                network_grants.inspect(host, port)
            self._baseline_destinations = frozenset(
                (self.routes[name].host, self.routes[name].port) for name in baseline_routes
            )
            destination_allowed = self._granted_destination_allowed
        self.socket_path = socket_path
        self.token = secrets.token_urlsafe(32)
        self._condition = threading.Condition()
        self._connections: set[socket.socket] = set()
        self._destination_allowed = destination_allowed
        self._policy_streams: dict[socket.socket, _PolicyStream] | None = (
            {} if destination_allowed is not None else None
        )
        self._slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        self._closed = False
        self._hosts_tmpdir: Path | None = None
        self.hosts_path: Path | None = None
        self._server = _TcpServer(str(socket_path), _TcpHandler)
        self._server.broker = self
        if destination_allowed is not None:
            self._server.service_actions = self.policy_changed
        claimed_grants = False
        try:
            if network_grants is not None:
                network_grants._claim(self.policy_changed)
                claimed_grants = True
            os.chmod(socket_path, 0o600)
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            self._thread.start()
        except BaseException:
            if claimed_grants and network_grants is not None:
                network_grants.close()
            self._server.server_close()
            socket_path.unlink(missing_ok=True)
            raise

    def _granted_destination_allowed(self, host: str, port: int) -> bool:
        # The broker condition is held: never wait for a grant writer's lock.
        assert self.network_grants is not None
        return (
            host,
            port,
        ) in self._baseline_destinations or self.network_grants.allows_without_waiting(host, port)

    @property
    def network_control_available(self) -> bool:
        """Require the owned broker lifetime to be serving."""
        return self.network_grants is not None and not self._closed and self._thread.is_alive()

    def network_grant_status(self, route: TcpEgressRoute) -> GrantEnforcementStatus | None:
        """Observe an exact owned route, retaining draining handlers as uncertain."""
        if self.network_grants is None or self.routes.get(route.name) != route:
            return None
        with self._condition:
            assert self._policy_streams is not None
            enforcing = self.network_control_available
            streams = [stream for stream in self._policy_streams.values() if stream.route == route]
            baseline = enforcing and (route.host, route.port) in self._baseline_destinations
            return GrantEnforcementStatus(
                enforcing=enforcing and not any(stream.denied for stream in streams),
                optional=True,
                baseline=baseline,
                traffic_stopped=baseline or not streams,
            )

    def policy_changed(self) -> None:
        """Recheck live effective access after a trusted in-process policy update.

        Release the policy's own lock before calling. Notifications carry no policy
        snapshot or version: stale notifications simply recheck the current decision.
        A denied open stays denied even if policy subsequently permits it again.
        """
        if self._policy_streams is None:
            return
        with self._condition:
            for stream in self._policy_streams.values():
                if not stream.denied and not self._stream_allowed(stream):
                    for connection in stream.sockets:
                        with contextlib.suppress(OSError):
                            connection.shutdown(socket.SHUT_RDWR)

    def _stream_allowed(self, stream: _PolicyStream) -> bool:
        if stream.denied:
            return False
        allowed = False
        if not self._closed:
            assert self._destination_allowed is not None
            with contextlib.suppress(Exception):
                allowed = self._destination_allowed(stream.route.host, stream.route.port) is True
        stream.denied = not allowed
        return allowed

    def _require_stream_access(self, stream: _PolicyStream) -> None:
        if not self._stream_allowed(stream):
            raise TcpEgressDenied("TCP egress destination is not currently allowed")

    def _connect_route(
        self, route: TcpEgressRoute, *, stream: _PolicyStream | None = None
    ) -> socket.socket:
        addresses = resolve_pinned_addresses(route)
        deadline = time.monotonic() + 10
        for index, address in enumerate(addresses):
            try:
                if stream is not None:
                    return self._dial_pinned(address, route.port, deadline=deadline, stream=stream)
                return self._dial_pinned(address, route.port, deadline=deadline)
            except OSError:
                if index == len(addresses) - 1:
                    raise
        raise TcpEgressDenied("TCP egress destination has no usable address")

    def _dial_pinned(
        self,
        pinned_ip: str,
        port: int,
        *,
        deadline: float | None = None,
        stream: _PolicyStream | None = None,
    ) -> socket.socket:
        if deadline is None:
            deadline = time.monotonic() + 10
        if time.monotonic() >= deadline:
            raise TimeoutError("TCP egress dial timed out")
        family = (
            socket.AF_INET6 if ipaddress.ip_address(pinned_ip).version == 6 else socket.AF_INET
        )
        upstream = socket.socket(family, socket.SOCK_STREAM)
        if stream is None:
            with self._condition:
                if self._closed:
                    upstream.close()
                    raise TcpEgressDenied("TCP egress broker is closed")
                self._connections.add(upstream)
        try:
            upstream.setblocking(False)
            if stream is None:
                error = upstream.connect_ex((pinned_ip, port))
            else:
                with self._condition:
                    if self._closed:
                        raise TcpEgressDenied("TCP egress broker is closed")
                    self._require_stream_access(stream)
                    stream.sockets.add(upstream)
                    self._connections.add(upstream)
                    error = upstream.connect_ex((pinned_ip, port))
            if error not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                raise OSError(error, "TCP egress dial failed")
            with selectors.DefaultSelector() as readiness:
                readiness.register(upstream, selectors.EVENT_WRITE)
                while error:
                    if self._closed:
                        raise TcpEgressDenied("TCP egress broker is closed")
                    if stream is not None:
                        with self._condition:
                            self._require_stream_access(stream)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("TCP egress dial timed out")
                    if readiness.select(timeout=min(remaining, 0.2)):
                        error = upstream.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if error:
                            raise OSError(error, "TCP egress dial failed")
            if stream is not None:
                with self._condition:
                    self._require_stream_access(stream)
            upstream.settimeout(10)
            return upstream
        except BaseException:
            with self._condition:
                self._connections.discard(upstream)
                if stream is not None:
                    stream.sockets.discard(upstream)
                self._condition.notify_all()
            upstream.close()
            raise

    def _relay(
        self, client: socket.socket, upstream: socket.socket, transferred: list[int]
    ) -> None:
        started = time.monotonic()
        last_activity = [started]
        failure: list[str | None] = [None]
        quota_lock = threading.Lock()
        input_done = threading.Event()

        def account(length: int) -> None:
            with quota_lock:
                transferred[0] += length
                last_activity[0] = time.monotonic()
                if transferred[0] > _MAX_BYTES:
                    raise TcpEgressDenied("TCP egress transfer limit exceeded")

        def pump_input() -> None:
            try:
                with selectors.DefaultSelector() as readiness:
                    readiness.register(client, selectors.EVENT_READ)
                    while True:
                        if self._closed:
                            raise TcpEgressDenied("TCP egress broker is closed")
                        if not readiness.select(timeout=1):
                            continue
                        kind, data = _read_frame(client)
                        if kind == b"Z" and not data:
                            upstream.shutdown(socket.SHUT_WR)
                            return
                        if kind != b"I" or not data:
                            raise TcpEgressDenied("TCP egress input frame is invalid")
                        account(len(data))
                        upstream.sendall(data)
            except (OSError, ValueError) as exc:
                failure[0] = str(exc)
                with contextlib.suppress(OSError):
                    upstream.shutdown(socket.SHUT_RDWR)
            finally:
                input_done.set()

        reader = threading.Thread(target=pump_input, daemon=True)
        reader.start()
        try:
            while True:
                if self._closed:
                    raise TcpEgressDenied("TCP egress broker is closed")
                if failure[0] is not None:
                    raise TcpEgressDenied(failure[0])
                now = time.monotonic()
                if now - started > _SESSION_SECONDS or now - last_activity[0] > _IDLE_SECONDS:
                    raise TcpEgressDenied("TCP egress connection timed out")
                try:
                    data = upstream.recv(_MAX_FRAME)
                except TimeoutError:
                    continue
                if not data:
                    _write_frame(client, b"Z", b"")
                    break
                account(len(data))
                _write_frame(client, b"O", data)
            while not input_done.wait(timeout=1):
                if self._closed:
                    raise TcpEgressDenied("TCP egress broker is closed")
                if failure[0] is not None:
                    raise TcpEgressDenied(failure[0])
                now = time.monotonic()
                if now - started > _SESSION_SECONDS or now - last_activity[0] > _IDLE_SECONDS:
                    raise TcpEgressDenied("TCP egress connection timed out")
            if failure[0] is not None:
                raise TcpEgressDenied(failure[0])
        finally:
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_RD)
            reader.join(timeout=2)

    def materialize_hosts_file(
        self,
        bindings: Sequence[TcpEgressLoopbackBinding],
        *,
        original_text: str,
    ) -> Path:
        """Write a parent-owned merged /etc/hosts overlay for Linux bwrap sandboxes."""
        host_to_ip: dict[str, str] = {}
        for binding in bindings:
            host_to_ip.setdefault(binding.host, binding.loopback_ip)
        rendered = render_sandbox_hosts(original_text, host_to_ip)
        tmpdir = create_private_tmpdir()
        try:
            hosts_file = tmpdir / "hosts"
            hosts_file.write_text(rendered, encoding="utf-8")
            os.chmod(hosts_file, 0o600)
        except BaseException:
            cleanup_private_tmpdir(tmpdir)
            raise
        previous = self._hosts_tmpdir
        self._hosts_tmpdir = tmpdir
        self.hosts_path = hosts_file
        if previous is not None:
            cleanup_private_tmpdir(previous)
        return hosts_file

    def _clear_hosts_overlay(self) -> None:
        if self._hosts_tmpdir is not None:
            cleanup_private_tmpdir(self._hosts_tmpdir)
            self._hosts_tmpdir = None
            self.hosts_path = None

    def stop(self) -> None:
        if self.network_grants is not None:
            self.network_grants.close()
        with self._condition:
            if self._closed:
                return
            self._closed = True
            active = tuple(self._connections)
        for sock in active:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        self._server.shutdown()
        self._server.server_close()
        with contextlib.suppress(OSError):
            self.socket_path.unlink(missing_ok=True)
        self._clear_hosts_overlay()
        self._thread.join(timeout=3)
        with self._condition:
            if not self._condition.wait_for(lambda: not self._connections, timeout=5):
                logger.error("TCP egress broker handlers did not stop")


def _read_base_hosts(path: Path) -> str:
    # Minimal containers may lack /etc/hosts; keep localhost resolving inside the overlay.
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "127.0.0.1 localhost\n"


def extract_hosts_ips(hosts_text: str) -> set[str]:
    """Collect valid IP addresses already present in an /etc/hosts file."""
    ips: set[str] = set()
    for line in hosts_text.splitlines():
        body = line.split("#", 1)[0].strip()
        if not body:
            continue
        token = body.split()[0]
        with contextlib.suppress(ValueError):
            ips.add(str(ipaddress.ip_address(token.split("%", 1)[0])))
    return ips


def _free_loopback_ips(reserved: set[str]) -> Iterator[str]:
    # Skip .0 and .255 host octets so every assigned IP is a conventional unicast host address.
    for address in _LOOPBACK_POOL.hosts():
        if address.packed[-1] in (0, 255):
            continue
        ip_str = str(address)
        if ip_str in reserved:
            continue
        reserved.add(ip_str)
        yield ip_str


def build_tcp_egress_loopback_bindings(
    routes: Sequence[TcpEgressRoute],
    *,
    reserved_ips: Iterable[str] = (),
) -> list[TcpEgressLoopbackBinding]:
    """Assign Linux loopback IPv4 listeners for hostname routes on unprivileged ports."""
    reserved = set(reserved_ips)
    eligible: list[tuple[TcpEgressRoute, str]] = []
    for route in routes:
        if route.port < _MIN_UNPRIVILEGED_PORT:
            continue
        host = route.host.lower()
        if host in _RESERVED_LOOPBACK_HOSTS:
            continue
        try:
            ipaddress.ip_address(host)
        except ValueError:
            eligible.append((route, host))

    route_count_by_target = Counter((host, route.port) for route, host in eligible)
    host_to_ip: dict[str, str] = {}
    free_ips = _free_loopback_ips(reserved)
    bindings: list[TcpEgressLoopbackBinding] = []
    for route, host in eligible:
        if route_count_by_target[(host, route.port)] > 1:
            logger.warning(
                "Skipping Linux loopback redirect for ambiguous TCP egress target %s:%d "
                "(route %r); use omnigent-egress-connect to select a route explicitly.",
                host,
                route.port,
                route.name,
            )
            continue
        loopback_ip = host_to_ip.get(host)
        if loopback_ip is None:
            loopback_ip = next(free_ips, None)
            if loopback_ip is None:
                raise ValueError("Exhausted Linux loopback addresses for tcp_egress routes")
            host_to_ip[host] = loopback_ip
        bindings.append(
            TcpEgressLoopbackBinding(
                name=route.name,
                host=host,
                loopback_ip=loopback_ip,
                port=route.port,
            )
        )
    return bindings


def render_sandbox_hosts(original_text: str, host_to_ip: Mapping[str, str]) -> str:
    """Strip redirected hostnames from existing lines and append loopback mappings."""
    if not host_to_ip:
        return original_text
    redirected = {host.lower(): ip for host, ip in host_to_ip.items()}
    preserved_lines: list[str] = []
    for raw_line in original_text.splitlines(keepends=True):
        content = raw_line.rstrip("\r\n")
        newline = raw_line[len(content) :]
        hash_index = content.find("#")
        if hash_index == -1:
            body, comment = content, ""
        else:
            body, comment = content[:hash_index], content[hash_index:]
        tokens = body.split()
        if len(tokens) < 2:
            preserved_lines.append(raw_line)
            continue
        ip_token, host_tokens = tokens[0], tokens[1:]
        remaining = [token for token in host_tokens if token.lower() not in redirected]
        if len(remaining) == len(host_tokens):
            preserved_lines.append(raw_line)
        elif remaining:
            rebuilt = f"{ip_token} {' '.join(remaining)}"
            if comment:
                rebuilt = f"{rebuilt} {comment}"
            preserved_lines.append(rebuilt + newline)
        # Drop lines whose only hostnames were redirected so stale entries cannot shadow loopback.
    merged = "".join(preserved_lines)
    if merged and not merged.endswith("\n"):
        merged += "\n"
    redirect_lines = [f"{ip} {host}\n" for host, ip in redirected.items()]
    return f"{merged}{_HOSTS_HEADER}\n{''.join(redirect_lines)}"


def attach_tcp_egress_to_policy(
    policy: SandboxPolicy,
    broker: TcpEgressBroker,
    *,
    base_hosts_path: Path = _DEFAULT_ETC_HOSTS,
) -> SandboxPolicy:
    """Attach the TCP broker socket and, on linux_bwrap, loopback /etc/hosts redirects."""
    hosts_path: str | None = None
    bindings: list[TcpEgressLoopbackBinding] | None = None
    if policy.backend_type == "linux_bwrap":
        original_text = _read_base_hosts(base_hosts_path)
        candidate_bindings = build_tcp_egress_loopback_bindings(
            tuple(broker.routes.values()),
            reserved_ips=extract_hosts_ips(original_text),
        )
        if candidate_bindings:
            materialized = broker.materialize_hosts_file(
                candidate_bindings, original_text=original_text
            )
            resolved_hosts = materialized.resolve(strict=False)
            if any(
                resolved_hosts.is_relative_to(write_root.resolve(strict=False))
                for write_root in policy.write_roots
            ):
                # Fall back to omnigent-egress-connect when a write grant covers the temp dir
                # so existing configs (e.g. write_paths: ["/tmp"]) still launch safely.
                broker._clear_hosts_overlay()
                logger.warning(
                    "Skipping Linux /etc/hosts loopback redirect because sandbox write_roots "
                    "cover the overlay temp directory; use omnigent-egress-connect instead."
                )
            else:
                hosts_path = str(materialized)
                bindings = candidate_bindings
    return replace(
        policy,
        tcp_egress_socket_path=str(broker.socket_path),
        tcp_egress_hosts_path=hosts_path,
        tcp_egress_loopback_bindings=bindings,
    )


def start_tcp_egress_broker(
    routes: Sequence[TcpEgressRoute],
    tmpdir: Path,
    *,
    destination_allowed: Callable[[str, int], bool] | None = None,
) -> TcpEgressBroker:
    return TcpEgressBroker(routes, tmpdir / _SOCKET_NAME, destination_allowed=destination_allowed)


def apply_tcp_egress_env(env: dict[str, str], broker: TcpEgressBroker) -> None:
    """Install a standalone connector in the sandbox scratch directory."""
    helper_path = broker.socket_path.parent / "omnigent-egress-connect"
    source = Path(tcp_egress_wire.__file__).read_text()
    command = shlex.join([sys.executable, "-I", "-c", source])
    helper_path.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    os.chmod(helper_path, 0o700)
    env[tcp_egress_wire.SOCKET_ENV] = str(broker.socket_path)
    env[tcp_egress_wire.TOKEN_ENV] = broker.token
    env[tcp_egress_wire.CONNECT_ENV] = str(helper_path)
    env["PATH"] = f"{helper_path.parent}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
