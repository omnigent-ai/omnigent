"""E2E regression test: idle sessions on a host must not load its runner zygote.

The host's runner zygote (``omnigent.runner._zygote``) is the OS parent of every
runner and every runner's harness, and it is single-threaded: the same thread
that answers exit-status questions also forks each new session's runner. Two
callers asked it about every child on a timer for the child's whole life (each
runner about its harness every 0.1 s, the host about each runner every 0.5 s),
and every question made the zygote ``waitpid`` each of its children in turn.
The cost grew with the square of the session count: about 0.8 CPU-seconds per
second at 96 idle sessions, and past about 130 the zygote was too busy to fork
new runners in time, so a new session's first message failed with a 503.

This test drives the real journey against a live server, a real host daemon
with its zygote, and the mock LLM:

1. open ``_IDLE_SESSIONS`` sessions on the host and finish one turn in each,
   so each holds an idle zygote-forked runner and harness;
2. measure the zygote's CPU use over ``_SAMPLE_S`` seconds while they idle;
3. start one more session and time its first reply.

Idle sessions do no work, so the zygote must stay nearly idle too, and the new
session must answer promptly. Runs against the mock LLM::

    pytest tests/e2e/test_host_zygote_idle_sessions_e2e.py -v
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import httpx
import psutil
import pytest
import yaml

from omnigent.process_logging import PROCESS_LOG_FILE_ENV_VAR
from tests._helpers.compat import apply_runner_env, runner_executable
from tests.e2e.conftest import (
    POLL_INTERVAL_S,
    lookup_agent_id,
    poll_session_until_terminal,
    send_user_message_to_session,
    set_fallback_mock_llm,
    upload_agent,
)
from tests.e2e.helpers import final_assistant_text

pytestmark = [
    pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="samples the zygote's CPU time from /proc; Linux only",
    ),
    pytest.mark.timeout(600),
]

# Enough idle sessions for the per-child cost to show: on the unfixed build the
# zygote spends roughly 0.1-0.3 CPU-seconds per second here, scaling with the
# square of this number.
_IDLE_SESSIONS = 48
# Sessions warmed at once. The host launches runners one at a time either way.
_WARM_CONCURRENCY = 8
# Idle window over which the zygote's CPU is measured.
_SAMPLE_S = 10.0
# Idle sessions do nothing, so their zygote should be close to idle: only its
# own once-a-second wakeups. Ten times below what the unfixed build spends.
_MAX_IDLE_ZYGOTE_CPU_MS_PER_S = 25.0
# Creating one more session, launching its runner and getting the reply to its
# first message. A few seconds on an idle host; generous for shared CI boxes.
_MAX_NEW_SESSION_REPLY_S = 30.0
_REPLY = "zygote-idle-ok"


@dataclass
class _HostDaemon:
    """A host daemon spawned for this test.

    :param proc: The daemon subprocess.
    :param host_id: Its pre-seeded host id, bare 32-char hex.
    :param workspace: Workspace directory for every session.
    """

    proc: subprocess.Popen[bytes]
    host_id: str
    workspace: Path


def _spawn_host_daemon(
    *, tmp_path: Path, live_server: str, mock_llm_server_url: str
) -> _HostDaemon:
    """Spawn an isolated host daemon (zygote on, the default) with mock-LLM env.

    :param tmp_path: Per-test temp dir used as the daemon's ``HOME``.
    :param live_server: Server URL the daemon registers with.
    :param mock_llm_server_url: Mock LLM base URL.
    :returns: The daemon handle.
    """
    omni_dir = tmp_path / ".omnigent"
    omni_dir.mkdir(parents=True, exist_ok=True)
    host_id = uuid.uuid4().hex
    (omni_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {"host": {"host_id": host_id, "name": f"e2e-zygote-idle-{uuid.uuid4().hex[:12]}"}},
            default_flow_style=False,
            sort_keys=True,
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    daemon_log = tmp_path / "host-daemon.log"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        PROCESS_LOG_FILE_ENV_VAR: str(daemon_log),
    }
    env.pop("OMNIGENT_RUNNER_ZYGOTE", None)  # the zygote is on by default
    with open(daemon_log, "w") as log_fh:
        proc = subprocess.Popen(
            [runner_executable(), "-m", "omnigent.host._daemon_entry", "--server", live_server],
            env=apply_runner_env(env),
            cwd=str(tmp_path),
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
        )
    return _HostDaemon(proc=proc, host_id=host_id, workspace=workspace)


def _wait_for_host_online(client: httpx.Client, host_id: str, timeout: float = 45.0) -> None:
    """Poll ``GET /v1/hosts`` until *host_id* is online.

    :param client: HTTP client pointed at the server.
    :param host_id: Host id to wait for.
    :param timeout: Max seconds to wait.
    :raises AssertionError: If the host never comes online.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get("/v1/hosts")
        if resp.status_code == 200 and any(
            h["host_id"] == host_id and h["status"] == "online" for h in resp.json()["hosts"]
        ):
            return
        time.sleep(POLL_INTERVAL_S)
    raise AssertionError(f"Host {host_id!r} did not come online within {timeout}s")


def _register_agent(client: httpx.Client, tmp_path: Path, mock_llm_server_url: str) -> str:
    """Register a minimal mock-LLM agent whose every turn replies ``_REPLY``.

    :param client: HTTP client pointed at the server.
    :param tmp_path: Per-test temp dir for the agent bundle.
    :param mock_llm_server_url: Mock LLM base URL.
    :returns: The agent id.
    """
    model = f"mock-zygote-idle-{uuid.uuid4().hex[:8]}"
    # A fallback outlives the queue, so every one of the many turns gets it.
    set_fallback_mock_llm(mock_llm_server_url, model, _REPLY)
    agent_dir = tmp_path / "zygote-idle-agent"
    agent_dir.mkdir()
    name = f"zygote-idle-{uuid.uuid4().hex[:8]}"
    (agent_dir / f"{name}.yaml").write_text(
        yaml.safe_dump(
            {
                "name": name,
                "description": "Minimal agent for the zygote idle-sessions e2e test.",
                "executor": {"harness": "openai-agents", "model": model},
                "prompt": "Reply tersely.",
            },
            sort_keys=False,
        )
    )
    return lookup_agent_id(client, upload_agent(client, agent_dir))


def _start_session_and_reply(client: httpx.Client, daemon: _HostDaemon, agent_id: str) -> None:
    """Create a session on the host, then send one message and wait for its reply.

    Creating the session launches its runner; the first message forks its
    harness. Both stay alive, idle, after the turn.

    :param client: HTTP client pointed at the server.
    :param daemon: The host to run on.
    :param agent_id: Agent to bind the session to.
    :raises AssertionError: If the session or its turn fails.
    """
    created = client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "host_id": daemon.host_id, "workspace": str(daemon.workspace)},
        timeout=120.0,
    )
    assert created.status_code in (200, 201), f"{created.status_code} {created.text[:500]}"
    session_id = created.json()["id"]
    response_id = send_user_message_to_session(client, session_id=session_id, content="hello")
    body = poll_session_until_terminal(
        client, session_id=session_id, response_id=response_id, timeout=120
    )
    assert body["status"] == "completed", f"turn failed: {body.get('error')}"
    assert _REPLY in final_assistant_text(body)


def _zygote(daemon: _HostDaemon) -> psutil.Process:
    """Return the daemon's runner zygote process.

    :param daemon: The host daemon.
    :returns: The zygote, a direct child of the daemon.
    :raises AssertionError: If the daemon has no zygote.
    """
    for child in psutil.Process(daemon.proc.pid).children():
        try:
            if "omnigent.runner._zygote" in " ".join(child.cmdline()):
                return child
        except psutil.NoSuchProcess:
            continue
    raise AssertionError("the host daemon has no runner zygote")


def _cpu_ms_per_s(proc: psutil.Process, seconds: float) -> float:
    """Measure *proc*'s CPU use (user + system) over *seconds* of wall time.

    :param proc: Process to sample.
    :param seconds: Wall-clock window.
    :returns: CPU milliseconds used per wall-clock second.
    """
    before = proc.cpu_times()
    started = time.monotonic()
    time.sleep(seconds)
    after = proc.cpu_times()
    elapsed = time.monotonic() - started
    used = (after.user - before.user) + (after.system - before.system)
    return used * 1000.0 / elapsed


def test_idle_sessions_leave_the_zygote_idle_and_new_sessions_fast(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """With many idle sessions on a host, its zygote stays idle and a new session answers fast.

    On the unfixed build every idle session kept the zygote busy (each check
    of one child's exit swept all children), so its CPU grew with the square
    of the session count and new launches queued behind it.
    """
    daemon = _spawn_host_daemon(
        tmp_path=tmp_path, live_server=live_server, mock_llm_server_url=mock_llm_server_url
    )
    try:
        _wait_for_host_online(http_client, daemon.host_id)
        agent_id = _register_agent(http_client, tmp_path, mock_llm_server_url)

        with ThreadPoolExecutor(max_workers=_WARM_CONCURRENCY) as pool:
            for future in [
                pool.submit(_start_session_and_reply, http_client, daemon, agent_id)
                for _ in range(_IDLE_SESSIONS)
            ]:
                future.result()

        zygote = _zygote(daemon)
        # One runner and one harness per idle session, all forked by the zygote.
        children = len(zygote.children())
        assert children >= 2 * _IDLE_SESSIONS, (
            f"expected a runner and a harness per session ({2 * _IDLE_SESSIONS}), "
            f"the zygote has {children} children"
        )
        time.sleep(2.0)  # let the last turns' teardown settle
        idle_cpu = _cpu_ms_per_s(zygote, _SAMPLE_S)

        started = time.monotonic()
        _start_session_and_reply(http_client, daemon, agent_id)
        new_session_reply_s = time.monotonic() - started

        print(
            f"idle sessions={_IDLE_SESSIONS} zygote children={children} "
            f"zygote cpu={idle_cpu:.1f} ms/s new session reply={new_session_reply_s:.2f}s"
        )
        assert idle_cpu < _MAX_IDLE_ZYGOTE_CPU_MS_PER_S, (
            f"With {_IDLE_SESSIONS} idle sessions the host's runner zygote used "
            f"{idle_cpu:.0f} ms of CPU per second (limit {_MAX_IDLE_ZYGOTE_CPU_MS_PER_S:.0f}). "
            "Idle sessions should cost it nothing: it is the one thread that forks "
            "every new session's runner."
        )
        assert new_session_reply_s < _MAX_NEW_SESSION_REPLY_S, (
            f"A new session took {new_session_reply_s:.1f}s to answer its first message "
            f"with {_IDLE_SESSIONS} idle sessions on the host "
            f"(limit {_MAX_NEW_SESSION_REPLY_S:.0f}s)."
        )
    finally:
        daemon.proc.send_signal(signal.SIGTERM)
        try:
            daemon.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            daemon.proc.kill()
            daemon.proc.wait()
