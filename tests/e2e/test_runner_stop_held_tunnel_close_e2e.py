"""Stopping a host-launched session must not wait out a front door that holds a closed tunnel open.

The host stops a session's runner with SIGTERM. The runner sends its tunnel's close frame
right away, and the server reads it. A front door between them (such as a managed
deployment's edge proxy) can keep the runner's TCP connection open for a while after that
close handshake. If the runner's tunnel exit waits for the TCP close, every stop waits for
the front door before the runner tears down and exits, and the user waits with it.

Journey: a real server, a real host daemon and its host-launched runner (openai-agents on
the mock model). The host and runner reach the server through a front door that keeps each
closed connection open for ``_HOLD_S``. Run one turn, POST ``stop_session``, and expect the
runner's tunnel to finish well inside the hold and the stop to return before the hold ends.

Run: uv run --no-sync pytest tests/e2e/test_runner_stop_held_tunnel_close_e2e.py -v
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import socketserver
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle, send_user_text
from tests.e2e.conftest import set_fallback_mock_llm

pytestmark = [pytest.mark.timeout(300), pytest.mark.min_runner_version("0.26.0")]

_REPO = Path(__file__).resolve().parents[2]
_MODEL = "mock-stop-held-close"
_REPLY = "STOP_HELD_CLOSE_REPLY"
# Longer than a healthy stop, shorter than the runner's 5 s graceful close budget.
_HOLD_S = 4.0
_LOG_LINE = re.compile(r"^\w+\s+(\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}) .*\| (.*)$")


class _HeldCloseFrontDoor:
    """Pipe TCP to the server; after the server closes, hold the client side open.

    Bytes flow both ways unchanged. When the server ends a connection, the client's
    connection stays open for ``hold_s`` before the door closes it.
    """

    def __init__(self, backend_port: int, hold_s: float) -> None:
        self._backend = ("127.0.0.1", backend_port)
        self._hold_s = hold_s
        door = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                door._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @staticmethod
    def _close(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def _pipe(self, source: socket.socket, destination: socket.socket, hold_s: float) -> None:
        try:
            while chunk := source.recv(65536):
                destination.sendall(chunk)
        except OSError:
            pass
        time.sleep(hold_s)
        self._close(destination)

    def _handle(self, client: socket.socket) -> None:
        try:
            upstream = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            self._close(client)
            return
        upstream.settimeout(None)
        to_server = threading.Thread(target=self._pipe, args=(client, upstream, 0.0), daemon=True)
        to_server.start()
        self._pipe(upstream, client, self._hold_s)
        to_server.join(timeout=self._hold_s + 5.0)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _log_time(runner_logs: list[Path], message: str) -> float | None:
    """Return the first runner-log timestamp of a line with *message*, in seconds."""
    for path in runner_logs:
        for line in path.read_text(errors="replace").splitlines():
            match = _LOG_LINE.match(line)
            if match and match.group(2).startswith(message):
                stamp = f"2000-{match.group(1)} +0000"
                return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S.%f %z").timestamp()
    return None


def test_stop_does_not_wait_for_a_held_tunnel_close(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock, key=_MODEL, text=_REPLY)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_env = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "TMPDIR"}}
    env = {"OMNIGENT_SKIP_ONBOARD": "1", "OMNIGENT_NO_UPDATE_CHECK": "1"}
    spec = {
        "name": "stop-held-close",
        "prompt": "Reply with the marker.",
        "executor": {
            "harness": "openai-agents",
            "model": _MODEL,
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock}/v1"},
        },
        "spawn": True,
        "skills_filter": "none",
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
    with contextlib.ExitStack() as resources:
        stack = resources.enter_context(
            server_runner(
                tmp_path / "stack",
                server_cwd=_REPO,
                base_env=base_env,
                server_env={**env, "OMNIGENT_RUNNER_TUNNEL_TOKEN": None},
                workspace=workspace,
                poll_interval=0.2,
            )
        )
        door = _HeldCloseFrontDoor(stack.port, _HOLD_S)
        resources.callback(door.close)
        client = resources.enter_context(
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=60)
        )
        host = resources.enter_context(
            isolated_host(
                tmp_path / "host",
                door.url,
                env=env,
                base_env=base_env,
                cwd=_REPO,
                ready=lambda started: started.wait_online(client, timeout=90),
            )
        )
        created = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
            metadata={"host_id": host.host_id, "workspace": str(workspace)},
        )
        created.raise_for_status()
        session_id = created.json()["session_id"]
        send_user_text(client, session_id=session_id, text="Say the marker.")

        finished: dict = {}

        def finished_turn() -> bool:
            snapshot = client.get(f"/v1/sessions/{session_id}").json()
            assert not snapshot.get("last_task_error"), snapshot["last_task_error"]
            finished.update(snapshot)
            return snapshot.get("status") == "idle" and _REPLY in json.dumps(snapshot)

        poll_until(finished_turn, timeout_s=120)
        runner_id = finished["runner_id"]
        assert client.get(f"/v1/runners/{runner_id}/status").json()["online"], "precondition"

        started = time.monotonic()
        stopped = client.post(f"/v1/sessions/{session_id}/events", json={"type": "stop_session"})
        stop_s = time.monotonic() - started
        assert stopped.status_code == 202, stopped.text
        poll_until(
            lambda: not client.get(f"/v1/runners/{runner_id}/status").json()["online"],
            timeout_s=30,
        )

        runner_logs = sorted((host.home / ".omnigent" / "logs" / "runner").glob("*.log"))
        signalled = _log_time(runner_logs, "runner exiting: received SIGTERM")
        tunnel_done = _log_time(runner_logs, "Runner tunnel attempt ended without retry")
        assert signalled is not None and tunnel_done is not None, runner_logs
        # The front door holds the closed tunnel for _HOLD_S; the runner must not wait for it.
        assert tunnel_done - signalled < _HOLD_S / 2, (
            f"runner tunnel finished {tunnel_done - signalled:.2f}s after SIGTERM"
        )
        assert stop_s < _HOLD_S, f"stop_session took {stop_s:.2f}s"
