"""E2E: `omnigent run --resume -p` sends to a session whose runner is only rate limited.

A real server of its own, a real host daemon and the runner it launches, with the
mock LLM behind the runner. The host's runner is the only one on the server. The
host and runner reach the server through the in-test proxy from the runner-tunnel
rate-limit E2E: it drops the session's runner tunnel and answers its WebSocket
upgrades with 429 and ``Retry-After`` while a limit lasts. The CLI talks to the
server directly.

During the limit the runner is alive on its host but not connected. The real
``omnigent run --resume <id> -p`` must send the prompt and print the reply once
the runner reconnects, as the web does. It must not refuse with "no online
runner" and tell the user to start another host, which adds load to the limit.

Run::

    uv run --no-sync pytest tests/e2e/test_run_resume_rate_limited_runner_e2e.py -v
"""

from __future__ import annotations

import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server, isolated_process_env
from tests._helpers.polling import poll_until
from tests.e2e.conftest import configure_mock_llm, lookup_agent_id, upload_agent
from tests.e2e.test_runner_tunnel_rate_limit_messages_e2e import (
    _runner_online,
    _RunnerTunnelLimiter,
    _session,
    _write_agent,
)

# Long enough to start the CLI while the runner is cut off, short enough that the
# server's hold ends well inside the CLI's 30 s request timeout.
_LIMIT_S = 15.0
_CLI_TIMEOUT_S = 150.0


def _run_resume(
    server_url: str, session_id: str, prompt: str, home: Path
) -> tuple[int, str, float]:
    """Run the real `omnigent run --resume <id> -p <prompt>`; return exit code, output, seconds."""
    home.mkdir(parents=True, exist_ok=True)
    env = isolated_process_env(home, {"TERM": "dumb"}, None)
    started = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.cli import main\n\nmain()\n",
            *("run", "--resume", session_id, "-p", prompt, "--server", server_url),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_CLI_TIMEOUT_S,
    )
    return proc.returncode, proc.stdout + proc.stderr, time.monotonic() - started


@pytest.mark.timeout(400)
def test_run_resume_sends_to_a_rate_limited_runner(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    run = uuid.uuid4().hex[:8].upper()
    markers = {label: f"RESUME_LIMIT_{label}_{run}" for label in ("CONTROL", "LIMITED")}
    for marker in markers.values():
        configure_mock_llm(mock_llm_server_url, [{"text": f"ACK {marker}"}], match=marker)
    with (
        isolated_local_server(tmp_path / "server") as server_url,
        httpx.Client(base_url=server_url, timeout=60.0, trust_env=False) as http_client,
    ):
        _limited_resume(server_url, http_client, tmp_path, mock_llm_server_url, markers)


def _limited_resume(
    server_url: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
    markers: dict[str, str],
) -> None:
    parsed = urlparse(server_url)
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

            # Positive control: the CLI resumes the session while its runner is connected.
            code, output, took = _run_resume(
                server_url, session_id, f"Reply with {markers['CONTROL']}", tmp_path / "cli-home"
            )
            assert code == 0 and f"ACK {markers['CONTROL']}" in output, (
                f"control resume failed (exit {code} in {took:.1f}s):\n{output[-3000:]}"
            )
            assert _session(http_client, session_id)["runner_id"] == runner_id

            proxy.limit_runner_tunnels(_LIMIT_S)
            limited_at = time.monotonic()
            # The server sees the runner tunnel drop; the runner process keeps retrying.
            poll_until(lambda: not _runner_online(http_client, runner_id), timeout_s=15)

            code, output, took = _run_resume(
                server_url, session_id, f"Reply with {markers['LIMITED']}", tmp_path / "cli-home"
            )
            started_after_s = time.monotonic() - limited_at - took
            print(
                f"limited resume: exit {code} in {took:.1f}s, started {started_after_s:.1f}s "
                f"into a {_LIMIT_S:.0f}s limit; runner online now: "
                f"{_runner_online(http_client, runner_id)}"
            )
            assert "no online runner" not in output and "host --server" not in output, (
                f"the CLI refused a session whose runner is only rate limited, and told the "
                f"user to start a host (exit {code} in {took:.1f}s):\n{output[-3000:]}"
            )
            assert code == 0 and f"ACK {markers['LIMITED']}" in output, (
                f"the resumed prompt was not answered (exit {code} in {took:.1f}s):\n"
                f"{output[-3000:]}"
            )
            assert proxy.throttled_upgrades > 0, "the runner never retried its tunnel"
            assert _session(http_client, session_id)["runner_id"] == runner_id, (
                "the resume moved the session off its host's runner"
            )
    finally:
        proxy.close()
