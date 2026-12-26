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

import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import psutil
import pytest
import yaml

from tests._helpers.cpu_budget import cpu_budgets_enabled
from tests._helpers.host import Host, isolated_host
from tests.e2e.conftest import (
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

# Enough idle sessions that any per-child polling cost in the zygote is measurable.
_IDLE_SESSIONS = 48
# Sessions warmed at once. The host launches runners one at a time either way.
_WARM_CONCURRENCY = 8
# Idle window over which the zygote's CPU is measured.
_SAMPLE_S = 10.0
# Idle sessions do nothing, so the zygote should only see its own once-a-second
# wakeups. Asserted in the CPU-budget lane (OMNIGENT_CPU_BUDGETS=1).
_MAX_IDLE_ZYGOTE_CPU_MS_PER_S = 25.0
# Creating one more session, launching its runner and getting the reply to its
# first message. A few seconds on an idle host; generous for shared CI boxes.
_MAX_NEW_SESSION_REPLY_S = 30.0
_REPLY = "zygote-idle-ok"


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


def _start_session_and_reply(
    client: httpx.Client, host: Host, workspace: Path, agent_id: str
) -> None:
    """Create a session on the host, then send one message and wait for its reply.

    Creating the session launches its runner; the first message forks its
    harness. Both stay alive, idle, after the turn.

    :param client: HTTP client pointed at the server.
    :param host: The host to run on.
    :param workspace: The session's workspace directory.
    :param agent_id: Agent to bind the session to.
    :raises AssertionError: If the session or its turn fails.
    """
    created = client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "host_id": host.host_id, "workspace": str(workspace)},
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


def _zygote(host: Host) -> psutil.Process:
    """Return the host daemon's runner zygote process.

    :param host: The host daemon.
    :returns: The zygote, a direct child of the daemon.
    :raises AssertionError: If the daemon has no zygote.
    """
    for child in psutil.Process(host.proc.pid).children():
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

    The regression: idle sessions kept the zygote busy checking their children's
    exits, at a cost that grew with the square of the session count, and new
    launches queued behind it. The host runs with its default zygote (isolated_host
    drops any inherited OMNIGENT_* opt-out).
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"}
    with isolated_host(tmp_path / "host", live_server, env=env) as host:
        host.wait_online(http_client, timeout=45)
        agent_id = _register_agent(http_client, tmp_path, mock_llm_server_url)

        with ThreadPoolExecutor(max_workers=_WARM_CONCURRENCY) as pool:
            for future in [
                pool.submit(_start_session_and_reply, http_client, host, workspace, agent_id)
                for _ in range(_IDLE_SESSIONS)
            ]:
                future.result()

        zygote = _zygote(host)
        # One runner and one harness per idle session, all forked by the zygote.
        children = len(zygote.children())
        assert children >= 2 * _IDLE_SESSIONS, (
            f"expected a runner and a harness per session ({2 * _IDLE_SESSIONS}), "
            f"the zygote has {children} children"
        )
        time.sleep(2.0)  # let the last turns' teardown settle
        idle_cpu = _cpu_ms_per_s(zygote, _SAMPLE_S)

        started = time.monotonic()
        _start_session_and_reply(http_client, host, workspace, agent_id)
        new_session_reply_s = time.monotonic() - started

        print(
            f"idle sessions={_IDLE_SESSIONS} zygote children={children} "
            f"zygote cpu={idle_cpu:.1f} ms/s new session reply={new_session_reply_s:.2f}s"
        )
        assert new_session_reply_s < _MAX_NEW_SESSION_REPLY_S, (
            f"A new session took {new_session_reply_s:.1f}s to answer its first message "
            f"with {_IDLE_SESSIONS} idle sessions on the host "
            f"(limit {_MAX_NEW_SESSION_REPLY_S:.0f}s)."
        )
        if cpu_budgets_enabled():
            assert idle_cpu < _MAX_IDLE_ZYGOTE_CPU_MS_PER_S, (
                f"With {_IDLE_SESSIONS} idle sessions the host's runner zygote used "
                f"{idle_cpu:.0f} ms of CPU per second "
                f"(limit {_MAX_IDLE_ZYGOTE_CPU_MS_PER_S:.0f}). Idle sessions should cost "
                "it nothing: it is the one thread that forks every new session's runner."
            )
