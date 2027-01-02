"""E2E: a host or runner whose tunnel credential is refused backs off, then recovers.

The platform's front door refuses a tunnel upgrade with 401 or 403 when the
credential is missing, expired or from a blocked network, while the same client's
REST calls still succeed. A host or runner that keeps dialing into that refusal at
its normal reconnect cadence never gets in and floods the front door. After one
retry with refreshed credentials it must back off on a growing schedule to a cap,
retry at most once per capped wait from then on, say that a new sign-in is
needed, and reconnect on its own, without a restart, once the refusal lifts.

The test puts a real TCP proxy in front of the e2e ``live_server`` and connects a
real host daemon through it, so the host and every runner it launches reach the
server only through the proxy. Once armed for one tunnel kind, the proxy drops
that kind's live tunnels and answers each new upgrade on its route with the
platform-shaped 401 or 403. Everything else, REST included, passes through, and
disarming it lets upgrades through again.

``OMNIGENT_TUNNEL_AUTH_RETRY_BASE_S`` shortens the backoff so it reaches its cap
within the test: 0.3 s doubling to 18 s, for the production 5 s to 5 minutes.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_tunnel_auth_rejection_backoff_e2e.py -v
"""

from __future__ import annotations

import contextlib
import itertools
import re
import socket
import socketserver
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until
from tests.e2e.conftest import lookup_agent_id, register_inline_agent

pytestmark = pytest.mark.min_runner_version("0.26.0")

# The backoff's first step, shortened from its production 5 s so the schedule fits.
_RETRY_BASE_S = 0.3
# The cap scales with the base: 18 s here, 5 minutes in production.
_RETRY_CAP_S = 60 * _RETRY_BASE_S
# Refusals to watch: the waits after the 8th and 9th are the first two at the cap.
_WATCH_REFUSALS = 10
# Generous for those ten on the shortened schedule (about a minute); main takes 30-70 s.
_WATCH_BUDGET_S = 150.0
# Once the refusal lifts, the next attempt (at most one jittered capped wait) gets in.
_RECOVER_BUDGET_S = 1.25 * _RETRY_CAP_S + 20.0
# What a runner logs as it takes its fatal auth exit (exit code 77).
_RUNNER_AUTH_EXIT = "runner exiting: runner tunnel rejected"
_TUNNEL_ROUTE = re.compile(r"/v1/(?P<kind>hosts|runners)/(?P<client_id>[^/?\s]+)/tunnel")
# The platform's auth-v2 refusals, as seen in production.
_REFUSAL_BODIES = {
    401: b'{"error_code":"401","message":"Credential was not sent or was of an unsupported '
    b'type for this API."}',
    403: b'{"error_code":"403","message":"Invalid access token. Token is expired."}',
}
_REASONS = {401: "Unauthorized", 403: "Forbidden"}


class _TunnelDoorProxy:
    """Forward TCP to the server; while armed, refuse one kind of tunnel upgrade.

    The proxy reads each connection's first request head. A tunnel upgrade for the
    armed kind (``"hosts"`` or ``"runners"``) gets the refusal and a close; every
    other connection is piped byte for byte. A tunnel counts as connected once the
    server accepted its upgrade and the client sent its first frame, and is kept so
    arming can drop it.
    """

    def __init__(self, backend_host: str, backend_port: int) -> None:
        self._backend = (backend_host, backend_port)
        self._lock = threading.Lock()
        self._refused_kind: str | None = None
        self._refusal = b""
        self._live: dict[str, list[socket.socket]] = {"hosts": [], "runners": []}
        # (monotonic time, client id) of each refused upgrade, per kind.
        self.refused: dict[str, list[tuple[float, str]]] = {"hosts": [], "runners": []}
        # Client ids of the tunnels that connected, per kind.
        self.connected: dict[str, list[str]] = {"hosts": [], "runners": []}
        proxy = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                proxy._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port: int = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def refuse(self, kind: str, status: int) -> None:
        """Refuse every new *kind* tunnel upgrade with *status*, and drop the live ones."""
        body = _REFUSAL_BODIES[status]
        head = (
            f"HTTP/1.1 {status} {_REASONS[status]}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode()
        with self._lock:
            self._refused_kind = kind
            self._refusal = head + body
            live, self._live[kind] = self._live[kind], []
        for sock in live:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def allow(self) -> None:
        """Stop refusing: new tunnel upgrades pass through to the server again."""
        with self._lock:
            self._refused_kind = None
            self._refusal = b""

    def _handle(self, client: socket.socket) -> None:
        head = b""
        try:
            client.settimeout(30.0)
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = client.recv(65536)
                if not chunk:
                    break
                head += chunk
        except OSError:
            client.close()
            return
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        route = _TUNNEL_ROUTE.fullmatch(rest.split(" ", 1)[0].split("?", 1)[0])
        kind = route["kind"] if method == "GET" and route is not None else None
        with self._lock:
            refusal = self._refusal if kind is not None and kind == self._refused_kind else None
            if refusal is not None and route is not None:
                self.refused[route["kind"]].append((time.monotonic(), route["client_id"]))
        if refusal is not None:
            with contextlib.suppress(OSError):
                client.sendall(refusal)
            client.close()
            return
        try:
            backend = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            client.close()
            return
        upgraded = threading.Event()

        def _on_server_reply(data: bytes) -> None:
            if data.startswith(b"HTTP/1.1 101"):
                upgraded.set()

        def _on_first_frame(_data: bytes) -> None:
            # The client sends frames only after its upgrade completed.
            if kind is not None and route is not None and upgraded.is_set():
                with self._lock:
                    self._live[kind].append(client)
                    self.connected[kind].append(route["client_id"])

        try:
            client.settimeout(None)
            backend.settimeout(None)
            backend.sendall(head)
            upstream = threading.Thread(
                target=self._pipe, args=(client, backend, _on_first_frame), daemon=True
            )
            upstream.start()
            self._pipe(backend, client, _on_server_reply)
            upstream.join()
        except OSError:
            pass
        finally:
            for sock in (client, backend):
                with contextlib.suppress(OSError):
                    sock.close()

    @staticmethod
    def _pipe(
        src: socket.socket,
        dst: socket.socket,
        on_first_chunk: Callable[[bytes], None] | None = None,
    ) -> None:
        try:
            while data := src.recv(65536):
                if on_first_chunk is not None:
                    on_first_chunk(data)
                    on_first_chunk = None
                dst.sendall(data)
        except OSError:
            # Either peer closing tears the pipe down; the caller closes both ends.
            pass
        finally:
            with contextlib.suppress(OSError):
                dst.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _timeline(times: list[float]) -> str:
    """Render refusal times relative to the first, for failure messages."""
    if not times:
        return "(none)"
    return " ".join(f"+{at - times[0]:.1f}s" for at in times)


def _schedule_failures(times: list[float], who: str) -> list[str]:
    """Check that the waits between refused upgrades grew and then held at the cap.

    :param times: When each refused upgrade arrived, oldest first.
    :param who: ``"host"`` or ``"runner"``, for the messages.
    :returns: One message per broken expectation; empty when the schedule held.
    """
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    shown = ", ".join(f"{gap:.1f}s" for gap in gaps) or "(none)"
    failures = []
    # gaps[0] is the prompt retry with refreshed credentials; gaps[1] the first backoff.
    if len(gaps) < 3 or gaps[-1] < 8 * max(gaps[1], 0.05):
        failures.append(f"the {who}'s waits between refused upgrades did not grow: {shown}")
    # At the cap the client dials at most once per capped wait.
    if len(gaps) < 2 or min(gaps[-2:]) < 0.9 * _RETRY_CAP_S:
        failures.append(
            f"the {who} kept dialing faster than once per {_RETRY_CAP_S:.0f}s capped wait "
            f"(5 minutes in production): {shown}"
        )
    return failures


def _refusal_times(proxy: _TunnelDoorProxy, kind: str, client_id: str) -> list[float]:
    """Return when each of *client_id*'s *kind* tunnel upgrades was refused."""
    return [at for at, cid in proxy.refused[kind] if cid == client_id]


def _wait_for(condition: Callable[[], bool], budget_s: float) -> bool:
    """Return whether *condition* held within *budget_s*, polling it."""
    try:
        poll_until(condition, timeout_s=budget_s)
    except AssertionError:
        return False
    return True


def _runner_logs(host_home: Path) -> str:
    """Return the host-launched runners' logs."""
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(log.read_text(errors="replace") for log in logs)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("status", [401, 403])
def test_host_with_a_refused_tunnel_credential_backs_off_and_recovers(
    live_server: str, http_client: httpx.Client, tmp_path: Path, status: int
) -> None:
    """A connected host whose tunnel upgrade is refused backs off to the cap, then reconnects.

    REST keeps working the whole time; only the host's tunnel upgrade is refused. The
    host keeps running, and once the refusal lifts the same process gets back in.
    """
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _TunnelDoorProxy(parsed.hostname, parsed.port)
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{proxy.port}",
            env={"OMNIGENT_TUNNEL_AUTH_RETRY_BASE_S": str(_RETRY_BASE_S)},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            host_id = host.host_id
            proxy.refuse("hosts", status)
            _wait_for(
                lambda: (
                    len(_refusal_times(proxy, "hosts", host_id)) >= _WATCH_REFUSALS
                    or host.proc.poll() is not None
                ),
                _WATCH_BUDGET_S,
            )
            refusals = _refusal_times(proxy, "hosts", host_id)
            exit_while_refused = host.proc.poll()
            connections = proxy.connected["hosts"].count(host_id)
            proxy.allow()
            recovered = exit_while_refused is None and _wait_for(
                lambda: proxy.connected["hosts"].count(host_id) > connections,
                _RECOVER_BUDGET_S,
            )
            host_log = host.log_path.read_text(errors="replace")
    finally:
        proxy.close()

    diagnostics = (
        f"\nhost {host_id}: {len(refusals)} refused upgrades at {_timeline(refusals)}; "
        f"exit code while refused: {exit_while_refused}\nhost log tail:\n{host_log[-3000:]}"
    )
    # Positive evidence: the connected host dialed into the refusal.
    assert refusals, "the host never redialed into the refused tunnel" + diagnostics

    failures = []
    if exit_while_refused is not None:
        failures.append(
            f"the host exited (code {exit_while_refused}) instead of retrying the refusal"
        )
    failures += _schedule_failures(refusals, "host")
    if "sign-in required" not in host_log.lower():
        failures.append("the host did not say that a new sign-in is required")
    if exit_while_refused is None and not recovered:
        failures.append(
            f"the host did not reconnect within {_RECOVER_BUDGET_S:.0f}s of the refusal lifting"
        )
    assert not failures, "\n".join(failures) + diagnostics


@pytest.mark.timeout(360)
def test_runner_with_a_refused_tunnel_credential_backs_off_and_recovers(
    live_server: str, http_client: httpx.Client, tmp_path: Path, mock_llm_server_url: str
) -> None:
    """A connected runner whose tunnel upgrade is refused backs off to the cap, then reconnects.

    The host's own tunnel and every REST call keep working; only the runner's tunnel
    upgrade is refused. The runner keeps running, and once the refusal lifts it gets
    back in.
    """
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _TunnelDoorProxy(parsed.hostname, parsed.port)
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{proxy.port}",
            env={
                "OMNIGENT_TUNNEL_AUTH_RETRY_BASE_S": str(_RETRY_BASE_S),
                "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
                "OPENAI_API_KEY": "mock-key",
            },
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_name = register_inline_agent(
                http_client,
                name=f"tunnel-auth-{uuid.uuid4().hex[:6]}",
                harness="openai-agents",
                model="gpt-5.4",
                profile="",
                prompt="Follow the user's instruction exactly.",
                mock_llm_base_url=f"{mock_llm_server_url}/v1",
            )
            workspace = tmp_path / "workspace"
            workspace.mkdir()
            created = http_client.post(
                "/v1/sessions",
                json={
                    "agent_id": lookup_agent_id(http_client, agent_name),
                    "host_id": host.host_id,
                    "workspace": str(workspace),
                },
            )
            assert created.is_success, f"create failed: HTTP {created.status_code} {created.text}"
            poll_until(lambda: bool(proxy.connected["runners"]), timeout_s=60)
            runner_id = proxy.connected["runners"][0]

            proxy.refuse("runners", 401)
            _wait_for(
                lambda: (
                    len(_refusal_times(proxy, "runners", runner_id)) >= _WATCH_REFUSALS
                    or _RUNNER_AUTH_EXIT in _runner_logs(host.home)
                ),
                _WATCH_BUDGET_S,
            )
            refusals = _refusal_times(proxy, "runners", runner_id)
            exited_while_refused = _RUNNER_AUTH_EXIT in _runner_logs(host.home)
            connections = proxy.connected["runners"].count(runner_id)
            proxy.allow()
            recovered = not exited_while_refused and _wait_for(
                lambda: proxy.connected["runners"].count(runner_id) > connections,
                _RECOVER_BUDGET_S,
            )
            runner_log = _runner_logs(host.home)
            host_log = host.log_path.read_text(errors="replace")
    finally:
        proxy.close()

    diagnostics = (
        f"\nrunner {runner_id}: {len(refusals)} refused upgrades at {_timeline(refusals)}"
        f"\nrunner log tail:\n{runner_log[-3000:]}\nhost log tail:\n{host_log[-2000:]}"
    )
    # Positive evidence: the connected runner dialed into the refusal.
    assert refusals, "the runner never redialed into the refused tunnel" + diagnostics

    failures = []
    if exited_while_refused:
        failures.append("the runner took its fatal auth exit instead of retrying the refusal")
    failures += _schedule_failures(refusals, "runner")
    if "sign-in required" not in runner_log.lower():
        failures.append("the runner did not say that a new sign-in is required")
    if not exited_while_refused and not recovered:
        failures.append(
            f"the runner did not reconnect within {_RECOVER_BUDGET_S:.0f}s of the refusal lifting"
        )
    assert not failures, "\n".join(failures) + diagnostics
