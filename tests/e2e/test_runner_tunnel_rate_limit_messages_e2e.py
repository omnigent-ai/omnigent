"""E2E: messages sent while a runner's tunnel is rate-limited are all answered.

A real server, a real host daemon and the runner it launches, with the mock
LLM behind the runner. The host and runner reach the server through an in-test
proxy that drops the session's runner tunnel and answers its WebSocket
upgrades with 429 and ``Retry-After`` for 30 s, as a rate limiter in front of
the server would. The host tunnel and the runner process are left alone. Two
user messages arrive during the limit.

Relaunching a live, throttled runner can't help: the replacement's tunnel is
throttled too, and replacing the runner can fail an overlapping message with
``400 wrong_replica``. Both messages must be accepted and answered once the
limit lifts, with at most one relaunch.

Run::

    uv run --no-sync pytest tests/e2e/test_runner_tunnel_rate_limit_messages_e2e.py -v
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import socket
import socketserver
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    lookup_agent_id,
    poll_session_until_terminal,
    send_user_message_to_session,
    upload_agent,
)

_LIMIT_S = 30.0
# The second message arrives while the first is still waiting for the runner.
_SECOND_MESSAGE_AFTER_S = 12.0
_RUNNER_TUNNEL_PATH = re.compile(r"^/v1/runners/[^/?]+/tunnel(?:\?|$)")
_LAUNCH_LINE = re.compile(r"Launched runner \S+ for workspace")
_AGENT_MODEL = "gpt-5.4"


class _RunnerTunnelLimiter:
    """Ingress proxy that can rate-limit runner tunnel upgrades.

    Forwards every connection byte for byte. During a limit it answers runner
    tunnel WebSocket upgrades with 429 and a ``Retry-After`` for the rest of
    the limit; starting one also drops the open runner tunnels.
    """

    def __init__(self, backend_host: str, backend_port: int) -> None:
        self._backend = (backend_host, backend_port)
        self._lock = threading.Lock()
        self._limit_ends_at = 0.0
        self._runner_tunnels: set[socket.socket] = set()
        self.throttled_upgrades = 0
        proxy = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                proxy._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @staticmethod
    def _close(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def _pipe(self, source: socket.socket, destination: socket.socket) -> None:
        try:
            while chunk := source.recv(65536):
                destination.sendall(chunk)
        except OSError:
            pass  # a dropped tunnel or teardown closed a socket mid-read
        finally:
            self._close(source)
            self._close(destination)

    def _handle(self, client: socket.socket) -> None:
        head = b""
        client.settimeout(30.0)
        with contextlib.suppress(OSError):
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        request_line = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        runner_tunnel = (
            len(request_line) > 1
            and _RUNNER_TUNNEL_PATH.match(request_line[1]) is not None
            and b"upgrade: websocket" in head.lower()
        )
        with self._lock:
            remaining_s = self._limit_ends_at - time.monotonic()
            throttled = runner_tunnel and remaining_s > 0
            self.throttled_upgrades += throttled
        if throttled:
            body = b'{"error":{"code":"rate_limited","message":"too many runner tunnel upgrades"}}'
            with contextlib.suppress(OSError):
                client.sendall(
                    b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: %d\r\n"
                    b"Content-Type: application/json\r\nContent-Length: %d\r\n"
                    b"Connection: close\r\n\r\n%s" % (math.ceil(remaining_s), len(body), body)
                )
            self._close(client)
            return
        try:
            upstream = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            self._close(client)
            return
        client.settimeout(None)
        upstream.settimeout(None)
        tracked = {client, upstream} if runner_tunnel else set()
        with self._lock:
            self._runner_tunnels |= tracked
        try:
            upstream.sendall(head)
            forward = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
            forward.start()
            self._pipe(upstream, client)
            forward.join(timeout=1.0)
        except OSError:
            self._close(client)
            self._close(upstream)
        finally:
            with self._lock:
                self._runner_tunnels -= tracked

    def limit_runner_tunnels(self, duration_s: float) -> None:
        """Drop the open runner tunnels and reject their upgrades for *duration_s*."""
        with self._lock:
            self._limit_ends_at = time.monotonic() + duration_s
            live = list(self._runner_tunnels)
        for sock in live:
            self._close(sock)

    def close(self) -> None:
        self.limit_runner_tunnels(0)
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _write_agent(tmp_path: Path) -> Path:
    """An openai-agents agent the host's runner serves from the mock LLM."""
    agent_dir = tmp_path / "rate-limited-tunnel-agent"
    agent_dir.mkdir()
    (agent_dir / "rate-limited-tunnel-agent.yaml").write_text(
        "name: rate-limited-tunnel-agent\n"
        "executor:\n"
        "  harness: openai-agents\n"
        f"  model: {_AGENT_MODEL}\n"
        "prompt: You are a terse test assistant. Follow the user's instruction exactly.\n"
    )
    return agent_dir


def _session(client: httpx.Client, session_id: str) -> dict:
    response = client.get(f"/v1/sessions/{session_id}")
    response.raise_for_status()
    return response.json()


def _runner_online(client: httpx.Client, runner_id: str) -> bool:
    response = client.get(f"/v1/runners/{runner_id}/status")
    return response.status_code == 200 and response.json().get("online") is True


def _launches(host_log: Path) -> int:
    return len(_LAUNCH_LINE.findall(host_log.read_text(errors="replace")))


def _answered(client: httpx.Client, mock_url: str, session_id: str, markers: list[str]) -> bool:
    """Whether each marker was stored and reached the agent's model, and a reply followed."""
    session = _session(client, session_id)
    items = session.get("items", [])
    roles = [(item.get("data") or {}).get("role") for item in items]
    asked = [
        index
        for index, item in enumerate(items)
        if roles[index] == "user" and any(marker in json.dumps(item) for marker in markers)
    ]
    replies = [index for index, role in enumerate(roles) if role == "assistant"]
    stored = json.dumps([items[index] for index in asked])
    model_inputs = json.dumps(get_mock_requests(mock_url, key=_AGENT_MODEL))
    # Messages that wait for the same runner may be answered in one turn.
    return (
        session.get("status") == "idle"
        and bool(asked and replies)
        and max(replies) > max(asked)
        and all(marker in stored and marker in model_inputs for marker in markers)
    )


@pytest.mark.timeout(300)
def test_messages_during_runner_tunnel_rate_limit_are_answered_without_relaunching(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    run = uuid.uuid4().hex[:8].upper()
    markers = {label: f"TUNNEL_LIMIT_{label}_{run}" for label in ("WARMUP", "FIRST", "SECOND")}
    for marker in markers.values():
        configure_mock_llm(mock_llm_server_url, [{"text": f"ACK {marker}"}], match=marker)
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _RunnerTunnelLimiter(parsed.hostname, parsed.port)
    try:
        with isolated_host(
            tmp_path / "host",
            proxy.url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=90),
        ) as host:
            agent_id = lookup_agent_id(
                http_client, upload_agent(http_client, _write_agent(tmp_path))
            )
            (tmp_path / "workspace").mkdir()
            created = http_client.post(
                "/v1/sessions",
                json={
                    "agent_id": agent_id,
                    "host_id": host.host_id,
                    "workspace": str(tmp_path / "workspace"),
                },
                timeout=120.0,
            )
            created.raise_for_status()
            session_id = created.json()["id"]
            runner_id = _session(http_client, session_id)["runner_id"]
            poll_until(lambda: _runner_online(http_client, runner_id), timeout_s=120)

            # Positive control: the session answers through the proxy before the limit.
            warmup = send_user_message_to_session(
                http_client, session_id=session_id, content=f"Reply with {markers['WARMUP']}"
            )
            warmup_turn = poll_session_until_terminal(
                http_client, session_id=session_id, response_id=warmup, timeout=120
            )
            assert warmup_turn["status"] == "completed", warmup_turn
            runner_id = _session(http_client, session_id)["runner_id"]
            launches_before = _launches(host.log_path)

            proxy.limit_runner_tunnels(_LIMIT_S)
            limited_at = time.monotonic()
            # The server sees the runner tunnel drop; the runner process keeps retrying.
            poll_until(lambda: not _runner_online(http_client, runner_id), timeout_s=15)

            results: dict[str, httpx.Response | Exception] = {}
            sent_at: dict[str, float] = {}
            waited_s: dict[str, float] = {}

            def post(label: str) -> None:
                sent_at[label] = time.monotonic()
                body = {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": f"Reply with {markers[label]}"}
                        ],
                    },
                }
                with httpx.Client(
                    base_url=live_server,
                    timeout=200.0,
                    headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
                ) as client:
                    try:
                        results[label] = client.post(
                            f"/v1/sessions/{session_id}/events", json=body
                        )
                    except httpx.HTTPError as exc:
                        results[label] = exc
                waited_s[label] = time.monotonic() - sent_at[label]

            senders = [
                threading.Thread(target=post, args=(label,)) for label in ("FIRST", "SECOND")
            ]
            senders[0].start()
            # Send the second 12 s later, or as soon as a replacement runner takes over.
            deadline = time.monotonic() + _SECOND_MESSAGE_AFTER_S
            while time.monotonic() < deadline:
                if _session(http_client, session_id)["runner_id"] != runner_id:
                    break
                time.sleep(0.25)
            senders[1].start()
            for sender in senders:
                sender.join(timeout=150.0)

            problems: list[str] = []
            accepted: list[str] = []
            for label in ("FIRST", "SECOND"):
                result = results.get(label)
                if isinstance(result, httpx.Response) and result.is_success:
                    accepted.append(markers[label])
                elif isinstance(result, httpx.Response):
                    status = f"HTTP {result.status_code} {result.text}"
                    problems.append(f"{label.lower()} message rejected: {status}")
                else:
                    problems.append(f"{label.lower()} message failed: {result!r}")
            try:
                poll_until(
                    lambda: _answered(http_client, mock_llm_server_url, session_id, accepted),
                    timeout_s=120,
                )
            except AssertionError:
                problems.append("the accepted messages were not all stored and answered")
            relaunches = _launches(host.log_path) - launches_before
            if relaunches > 1:
                problems.append(f"{relaunches} runners relaunched for the throttled one (max 1)")
            summary = (
                f"limit {_LIMIT_S:.0f}s, throttled upgrades {proxy.throttled_upgrades}, "
                f"relaunches {relaunches}, runner {runner_id} -> "
                f"{_session(http_client, session_id)['runner_id']}; "
                + "; ".join(
                    f"{label.lower()} sent at +{sent_at[label] - limited_at:.1f}s: "
                    f"{getattr(results.get(label), 'status_code', results.get(label))} "
                    f"after {waited_s.get(label, float('nan')):.1f}s"
                    for label in ("FIRST", "SECOND")
                )
            )
            print(summary)
            assert proxy.throttled_upgrades > 0, "the runner never retried its tunnel"
            assert not problems, "\n".join([*problems, summary]) + (
                f"\n\nhost log tail:\n{host.log_path.read_text(errors='replace')[-3000:]}"
            )
    finally:
        proxy.close()


# Short enough that the messages wait inside the ordinary connect grace, so no
# runner is relaunched and only the order the waiting messages resume in matters.
_ORDER_LIMIT_S = 5.0
_ORDER_TRIALS = 5
_ORDER_LABELS = ("FIRST", "SECOND", "THIRD")


def _post_messages_one_second_apart(
    base_url: str, session_id: str, markers: dict[str, str]
) -> dict[str, int | str]:
    """POST one user message per label, 1 s apart, each on its own connection."""
    statuses: dict[str, int | str] = {}

    def post(label: str) -> None:
        body = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": f"Reply with {markers[label]}"}],
            },
        }
        with httpx.Client(
            base_url=base_url, timeout=200.0, headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
        ) as client:
            try:
                statuses[label] = client.post(
                    f"/v1/sessions/{session_id}/events", json=body
                ).status_code
            except httpx.HTTPError as exc:
                statuses[label] = repr(exc)

    senders = [threading.Thread(target=post, args=(label,)) for label in markers]
    for sender in senders:
        sender.start()
        time.sleep(1.0)
    for sender in senders:
        sender.join(timeout=150.0)
    return statuses


@pytest.mark.timeout(600)
def test_messages_waiting_for_a_throttled_runner_are_stored_in_send_order(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _RunnerTunnelLimiter(parsed.hostname, parsed.port)
    trials: list[dict[str, object]] = []
    try:
        with isolated_host(
            tmp_path / "host",
            proxy.url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=90),
        ) as host:
            agent_id = lookup_agent_id(
                http_client, upload_agent(http_client, _write_agent(tmp_path))
            )
            (tmp_path / "workspace").mkdir()
            created = http_client.post(
                "/v1/sessions",
                json={
                    "agent_id": agent_id,
                    "host_id": host.host_id,
                    "workspace": str(tmp_path / "workspace"),
                },
                timeout=120.0,
            )
            created.raise_for_status()
            session_id = created.json()["id"]
            poll_until(
                lambda: _runner_online(
                    http_client, _session(http_client, session_id)["runner_id"]
                ),
                timeout_s=120,
            )
            warmup = f"SEND_ORDER_WARMUP_{uuid.uuid4().hex[:8].upper()}"
            configure_mock_llm(mock_llm_server_url, [{"text": f"ACK {warmup}"}], match=warmup)
            warmup_turn = poll_session_until_terminal(
                http_client,
                session_id=session_id,
                response_id=send_user_message_to_session(
                    http_client, session_id=session_id, content=f"Reply with {warmup}"
                ),
                timeout=120,
            )
            assert warmup_turn["status"] == "completed", warmup_turn

            for trial in range(_ORDER_TRIALS):
                run = uuid.uuid4().hex[:8].upper()
                markers = {label: f"SEND_ORDER_{trial}_{label}_{run}" for label in _ORDER_LABELS}
                for marker in markers.values():
                    configure_mock_llm(
                        mock_llm_server_url, [{"text": f"ACK {marker}"}], match=marker
                    )
                runner_id = _session(http_client, session_id)["runner_id"]
                launches_before = _launches(host.log_path)
                proxy.limit_runner_tunnels(_ORDER_LIMIT_S)
                poll_until(
                    lambda runner=runner_id: not _runner_online(http_client, runner),
                    timeout_s=15,
                )
                statuses = _post_messages_one_second_apart(live_server, session_id, markers)
                assert all(
                    isinstance(statuses.get(label), int) and 200 <= statuses[label] < 300
                    for label in _ORDER_LABELS
                ), f"trial {trial}: a message was not accepted: {statuses}"
                poll_until(
                    lambda wanted=list(markers.values()): _answered(
                        http_client, mock_llm_server_url, session_id, wanted
                    ),
                    timeout_s=120,
                )
                stored = [
                    label
                    for item in _session(http_client, session_id).get("items", [])
                    if (item.get("data") or {}).get("role") == "user"
                    for label, marker in markers.items()
                    if marker in json.dumps(item)
                ]
                trials.append(
                    {
                        "trial": trial,
                        "stored": stored,
                        "relaunches": _launches(host.log_path) - launches_before,
                    }
                )
            print(f"send-order trials: {json.dumps(trials)}")
            assert proxy.throttled_upgrades > 0, "the runner never retried its tunnel"
            out_of_order = [t for t in trials if t["stored"] != list(_ORDER_LABELS)]
            assert not out_of_order, (
                f"messages sent {' -> '.join(_ORDER_LABELS)} 1 s apart while the runner "
                f"reconnected were stored out of order in {len(out_of_order)} of "
                f"{_ORDER_TRIALS} trials: {json.dumps(trials)}"
            )
    finally:
        proxy.close()
