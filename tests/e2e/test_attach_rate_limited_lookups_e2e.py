"""E2E: joining a live session from the CLI waits out a rate-limited session lookup.

A real server of its own, a real host daemon and the runner it launches, on the mock LLM,
with a session on that host. The CLI reaches the server through the in-test door from the
``omnigent run`` rate-limit E2E: it lets a given number of ``GET /v1/sessions/{id}``
lookups through, then answers the next two with 429 and ``Retry-After``.

``omnigent attach <id>`` and interactive ``omnigent run --resume <id>`` read the session
before they join it: a check that it is live, then the facts the REPL needs (its runner,
agent and harness). ``run --resume`` first probes whether it is a native session. Each
case rate limits one of those lookups. The real CLI must wait it out and join the session.
It must not say there is no live session, or that the host is offline: that advice sends
the user to start a new run or reconnect a host while the limit lasts.

Run::

    uv run --no-sync pytest tests/e2e/test_attach_rate_limited_lookups_e2e.py -v
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server, isolated_process_env
from tests._helpers.polling import poll_until
from tests.e2e.conftest import lookup_agent_id, upload_agent
from tests.e2e.test_run_rate_limit_retry_e2e import (
    _RATE_LIMIT_BODY,
    _RATE_LIMIT_HEADERS,
    _RETRY_LINE,
    _Door,
)
from tests.e2e.test_runner_tunnel_rate_limit_messages_e2e import (
    _runner_online,
    _session,
    _write_agent,
)

pexpect = pytest.importorskip("pexpect")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SESSION_LOOKUP = r"/v1/sessions/[^/]+"
_WRONG_ADVICE = ("No live session", "has no online runner", "host is offline")


@dataclass(frozen=True)
class _Rig:
    server_url: str
    session_id: str


@pytest.fixture(scope="module")
def rig(tmp_path_factory: pytest.TempPathFactory, mock_llm_server_url: str) -> Iterator[_Rig]:
    """A server, a host with its runner online, and a session on that host."""
    root = tmp_path_factory.mktemp("attach-rig")
    with (
        isolated_local_server(root / "server") as server_url,
        httpx.Client(base_url=server_url, timeout=60.0, trust_env=False) as http_client,
        isolated_host(
            root / "host",
            server_url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=90),
        ) as host,
    ):
        agent_id = lookup_agent_id(http_client, upload_agent(http_client, _write_agent(root)))
        (root / "workspace").mkdir()
        created = http_client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_id": host.host_id,
                "workspace": str(root / "workspace"),
            },
            timeout=120.0,
        )
        created.raise_for_status()
        session_id = created.json()["id"]
        runner_id = _session(http_client, session_id)["runner_id"]
        poll_until(lambda: _runner_online(http_client, runner_id), timeout_s=120)
        yield _Rig(server_url, session_id)


def _join(rig: _Rig, server_url: str, command: str, home: Path) -> tuple[bool, str]:
    """Run the real CLI's join command under a PTY; return whether it reached the REPL."""
    from tests.e2e.omnigent._pexpect_harness import (
        PROMPT_READY,
        STATE_SLEEPING,
        clean_exit,
        ensure_repl_test_theme_env,
        strip_ansi,
    )

    home.mkdir(parents=True, exist_ok=True)
    env = ensure_repl_test_theme_env(isolated_process_env(home, {}, None))
    args = (
        ("attach", rig.session_id, "--server", server_url)
        if command == "attach"
        else ("run", "--server", server_url, "--resume", rig.session_id)
    )
    child = pexpect.spawn(
        sys.executable,
        ["-c", "from omnigent.cli import main\n\nmain()\n", *args],
        env={**env, "TERM": "xterm-256color", "LINES": "40", "COLUMNS": "120"},
        cwd=str(_REPO_ROOT),
        encoding="utf-8",
        codec_errors="replace",
        timeout=120,
        dimensions=(40, 120),
    )
    try:
        index = child.expect([STATE_SLEEPING, PROMPT_READY, pexpect.EOF], timeout=120)
        return index != 2, strip_ansi(child.before or "")
    finally:
        clean_exit(child, timeout=15)


@pytest.mark.timeout(300)
def test_joining_without_a_limit_reaches_the_repl(rig: _Rig, tmp_path: Path) -> None:
    """Positive control: both commands join the session when nothing is rate limited."""
    for command in ("attach", "run-resume"):
        joined, output = _join(rig, rig.server_url, command, tmp_path / command)
        assert joined, f"`{command}` did not join the live session:\n{output[-3000:]}"


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("command", "lookups_before"),
    [("attach", 0), ("attach", 1), ("run-resume", 1), ("run-resume", 2)],
    ids=[
        "attach-live-check",
        "attach-session-facts",
        "run-resume-live-check",
        "run-resume-session-facts",
    ],
)
def test_joining_waits_out_a_rate_limited_session_lookup(
    rig: _Rig, tmp_path: Path, command: str, lookups_before: int
) -> None:
    door = _Door(
        rig.server_url,
        429,
        _RATE_LIMIT_HEADERS,
        _RATE_LIMIT_BODY,
        times=2,
        route=("GET", _SESSION_LOOKUP),
        after=lookups_before,
    )
    try:
        joined, output = _join(rig, door.url, command, tmp_path / "cli-home")
    finally:
        door.close()
    print(
        f"{command} with lookup {lookups_before + 1} limited: joined={joined}, "
        f"rejected {len(door.rejected)}\n{output[-1500:]}"
    )

    assert door.rejected, f"the lookup was never rate limited:\n{output[-3000:]}"
    wrong = [advice for advice in _WRONG_ADVICE if advice in output]
    assert not wrong, (
        f"`{command}` treated a rate-limited lookup as a dead session ({wrong}):\n{output[-3000:]}"
    )
    assert joined, f"`{command}` did not join the live session:\n{output[-3000:]}"
    # Both 429s were waited out, and each wait was told.
    assert len(door.rejected) == 2, output[-3000:]
    assert len(_RETRY_LINE.findall(output)) == 2, output[-3000:]
