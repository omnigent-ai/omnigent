"""E2E: a message the server holds for a rate-limited runner isn't reported as a failed send.

A real server of its own, a real host daemon and the runner it launches, with the mock LLM
behind the runner. The host and runner reach the server through the in-test proxy from the
runner-tunnel rate-limit E2E: during a limit it drops the session's runner tunnel and
answers its upgrades with 429 and ``Retry-After``. The SDK and the REPL talk to the server
directly.

The runner stays alive on its host, so the server holds a user message until the runner
reconnects. The limit outlasts the SDK's default 30 s request timeout:

- The SDK's ``sessions.post_event``, on a client with default settings, returns the
  server's acknowledgement once the runner is back, and the message is answered. It does
  not raise a timeout while the server still holds the message.
- The REPL (``omnigent run --resume <id>``, already in the conversation) says the send is
  still going, then shows the reply, with no error panel.

Run::

    uv run --no-sync pytest tests/e2e/test_send_held_for_rate_limited_runner_e2e.py -v
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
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

pexpect = pytest.importorskip("pexpect")

# Past the SDK's default 30 s request timeout, with room inside the 60 s the server waits
# for a runner its host reports alive.
_LIMIT_S = 40.0
_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class _Rig:
    server_url: str
    http: httpx.Client
    proxy: _RunnerTunnelLimiter
    session_id: str
    runner_id: str


@contextlib.contextmanager
def _rig(tmp_path: Path, mock_llm_server_url: str) -> Iterator[_Rig]:
    """A server, a host whose runner tunnel can be limited, and a session on its runner."""
    with (
        isolated_local_server(tmp_path / "server") as server_url,
        httpx.Client(base_url=server_url, timeout=60.0, trust_env=False) as http_client,
    ):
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
                yield _Rig(server_url, http_client, proxy, session_id, runner_id)
        finally:
            proxy.close()


def _limit_the_runner(rig: _Rig) -> None:
    rig.proxy.limit_runner_tunnels(_LIMIT_S)
    # The server sees the runner tunnel drop; the runner process keeps retrying.
    poll_until(lambda: not _runner_online(rig.http, rig.runner_id), timeout_s=15)


def _replied(rig: _Rig, text: str) -> bool:
    items = _session(rig.http, rig.session_id).get("items", [])
    return any(
        (item.get("data") or {}).get("role") == "assistant" and text in json.dumps(item)
        for item in items
    )


async def _sdk_send(server_url: str, session_id: str, text: str) -> object:
    """Post a user message the way a script does, with the SDK's default client settings."""
    from omnigent_client import OmnigentClient

    message = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }
    async with OmnigentClient(server_url) as client:
        try:
            return await client.sessions.post_event(session_id, message)
        except Exception as exc:  # the test reports what the script would see
            return exc


@pytest.mark.timeout(400)
def test_sdk_send_held_for_a_rate_limited_runner_returns_once_delivered(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    marker = f"HELD_SDK_{uuid.uuid4().hex[:8].upper()}"
    configure_mock_llm(mock_llm_server_url, [{"text": f"ACK {marker}"}], match=marker)
    with _rig(tmp_path, mock_llm_server_url) as rig:
        _limit_the_runner(rig)
        started = time.monotonic()
        outcome = asyncio.run(_sdk_send(rig.server_url, rig.session_id, f"Reply with {marker}"))
        took = time.monotonic() - started
        print(f"SDK post_event: {outcome!r} after {took:.1f}s")

        assert not isinstance(outcome, BaseException), (
            f"the SDK reported a send the server was still holding as failed after "
            f"{took:.1f}s: {outcome!r}"
        )
        assert isinstance(outcome, dict) and outcome.get("item_id"), outcome
        # Positive evidence the hold ran: it outlasted the SDK's default timeout.
        assert took > 30.0, f"the server answered in {took:.1f}s; the hold wasn't exercised"
        poll_until(lambda: _replied(rig, f"ACK {marker}"), timeout_s=120)
        assert rig.proxy.throttled_upgrades > 0, "the runner never retried its tunnel"


@pytest.mark.timeout(400)
def test_repl_send_held_for_a_rate_limited_runner_waits_for_the_reply(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    from tests.e2e.omnigent._pexpect_harness import (
        clean_exit,
        ensure_repl_test_theme_env,
        strip_ansi,
        submit_prompt,
        wait_for_ready,
    )

    run = uuid.uuid4().hex[:8].upper()
    markers = {label: f"HELD_REPL_{label}_{run}" for label in ("CONTROL", "LIMITED")}
    for marker in markers.values():
        configure_mock_llm(mock_llm_server_url, [{"text": f"ACK {marker}"}], match=marker)
    with _rig(tmp_path, mock_llm_server_url) as rig:
        home = tmp_path / "cli-home"
        home.mkdir()
        env = ensure_repl_test_theme_env(isolated_process_env(home, {}, None))
        child = pexpect.spawn(
            sys.executable,
            [
                "-c",
                "from omnigent.cli import main\n\nmain()\n",
                *("run", "--server", rig.server_url, "--resume", rig.session_id),
            ],
            env={**env, "TERM": "xterm-256color", "LINES": "40", "COLUMNS": "120"},
            cwd=str(_REPO_ROOT),
            encoding="utf-8",
            codec_errors="replace",
            timeout=180,
            dimensions=(40, 120),
        )
        child.logfile_read = (tmp_path / "repl.log").open("w", encoding="utf-8")
        try:
            wait_for_ready(child, timeout=120)
            # Positive control: a send while the runner is connected is answered at once.
            submit_prompt(child, f"Reply with {markers['CONTROL']}")
            child.expect(f"ACK {markers['CONTROL']}", timeout=90)
            control = strip_ansi(child.before or "")
            assert "Still sending" not in control, control[-2000:]
            wait_for_ready(child, timeout=60)

            _limit_the_runner(rig)
            submit_prompt(child, f"Reply with {markers['LIMITED']}")
            started = time.monotonic()
            index = child.expect([r"\[server\]", f"ACK {markers['LIMITED']}"], timeout=180)
            took = time.monotonic() - started
            shown = strip_ansi(child.before or "")
            print(
                f"REPL limited send: {'error panel' if index == 0 else 'reply'} after {took:.1f}s"
            )

            assert index == 1, (
                f"the REPL showed an error for a send the server was still holding "
                f"({took:.1f}s in):\n{shown[-3000:]}"
            )
            assert "Still sending" in shown, (
                f"the REPL gave no sign that the send was still going:\n{shown[-3000:]}"
            )
            assert took > 30.0, f"the reply came in {took:.1f}s; the hold wasn't exercised"
            assert rig.proxy.throttled_upgrades > 0, "the runner never retried its tunnel"
        finally:
            clean_exit(child, timeout=15)
