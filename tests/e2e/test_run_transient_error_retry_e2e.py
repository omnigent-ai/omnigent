"""E2E: with ``transient_error_retries`` on, ``omnigent run`` rides out a gateway error.

A real server with a registered agent and its runner, and the real ``omnigent`` CLI,
entered through ``main()`` as the console script does. The CLI reaches the server
through the door from :mod:`tests.e2e.test_run_rate_limit_retry_e2e`: an HTTP proxy that
answers one route with a failure the first few times and forwards everything else.

- A 502, 503 or 504, or a connection reset, on a read the CLI makes (the session that
  ``--resume`` loads) is waited out within the CLI's retry budget. The CLI says so on
  stderr and the prompt is answered once the failure stops, with no user action. This is
  what a server rollout behind a gateway looks like to the CLI.
- A 502 on the prompt's send (a POST without a key) is never re-sent, so a message the
  server may have taken is not posted twice. The run fails after one send.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_run_transient_error_retry_e2e.py -v
"""

from __future__ import annotations

import re
import socket
import struct
import subprocess
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_process_env
from tests.e2e.conftest import configure_mock_llm
from tests.e2e.test_run_rate_limit_retry_e2e import (
    _SEND_ROUTE,
    _SESSION_ROUTE,
    _Door,
    _Server,
    server,  # noqa: F401  (pytest fixture)
)

_FEATURES = {"OMNIGENT_FEATURES": "transient_error_retries"}
_RETRY_LINE = re.compile(
    r"(Server temporarily unavailable \(\d{3}\)|Couldn't reach the server); retrying in \d+ s\."
)
_GATEWAY_BODY = {"error": {"code": "unavailable", "message": "upstream unavailable"}}
_RESET = 0


class _FlakyDoor(_Door):
    """The door, where status ``0`` resets the connection instead of answering."""

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        path = handler.path.split("?", 1)[0]
        matches = handler.command == self.route[0] and re.fullmatch(self.route[1], path)
        if self.status == _RESET and matches:
            with self._lock:
                reset = self.times is None or len(self.rejected) < self.times
                if reset:
                    self._matched += 1
                    self.rejected.append(time.monotonic())
            if reset:
                # Abort the TCP connection without a response: the client sees a reset.
                handler.connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                handler.connection.close()
                handler.close_connection = True
                return
        # Past its failures the base door forwards, whatever its status.
        super()._serve(handler)


def _run(home: Path, server_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``omnigent run *args`` with ``transient_error_retries`` on, isolated under *home*."""
    home.mkdir(parents=True, exist_ok=True)
    env = isolated_process_env(home, {"TERM": "dumb", **_FEATURES}, None)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.cli import main\n\nmain()\n",
            *("run", "--server", server_url, *args),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=240,
    )


@pytest.mark.parametrize("status", [502, 503, 504, _RESET], ids=["502", "503", "504", "reset"])
def test_run_rides_out_a_transient_failure_on_the_session_lookup(
    server: _Server,  # noqa: F811
    tmp_path: Path,
    mock_llm_server_url: str,
    status: int,
) -> None:
    home = tmp_path / "cli-home"
    # Positive control, and the session to resume: a run with no door.
    first = _run(home, server.base_url, "--agent", server.agent_name, "-p", "Say hello.")
    assert first.returncode == 0 and server.marker in first.stdout, first.stdout + first.stderr
    sessions = httpx.get(
        f"{server.base_url}/v1/sessions", params={"visibility": "all"}, trust_env=False
    ).json()["data"]
    assert len(sessions) == 1, sessions
    token = f"RODE_OUT_{uuid.uuid4().hex[:8].upper()}"
    configure_mock_llm(mock_llm_server_url, [{"text": f"ACK {token}"}], match=token)
    door = _FlakyDoor(
        server.base_url,
        status,
        {"content-type": "application/json"},
        _GATEWAY_BODY,
        times=2,
        route=("GET", _SESSION_ROUTE),
    )
    try:
        proc = _run(home, door.url, "--resume", sessions[0]["id"], "-p", f"Reply with {token}")
    finally:
        door.close()
    output = proc.stdout + proc.stderr
    print(f"exit {proc.returncode}; lookups failed {len(door.rejected)}\n{output}")

    assert door.rejected, f"the run never made the lookup through the door:\n{output}"
    assert proc.returncode == 0, (
        f"`run --resume` failed at a transient {status or 'reset'} instead of riding it out:\n"
        f"{output}"
    )
    assert f"ACK {token}" in proc.stdout, output
    assert len(door.rejected) == 2, output
    assert len(_RETRY_LINE.findall(proc.stderr)) == 2, output
    assert "Traceback (most recent call last)" not in output, output


def test_run_never_resends_a_send_that_got_a_gateway_error(
    server: _Server,  # noqa: F811
    tmp_path: Path,
) -> None:
    door = _FlakyDoor(
        server.base_url,
        502,
        {"content-type": "application/json"},
        _GATEWAY_BODY,
        times=None,
        route=("POST", _SEND_ROUTE),
    )
    try:
        proc = _run(
            tmp_path / "cli-home", door.url, "--agent", server.agent_name, "-p", "Say hello."
        )
    finally:
        door.close()
    output = proc.stdout + proc.stderr

    assert proc.returncode != 0, output
    assert len(door.rejected) == 1, f"the send was re-sent after a 502:\n{output}"
    assert not _RETRY_LINE.search(proc.stderr), output
    assert server.marker not in proc.stdout, output
