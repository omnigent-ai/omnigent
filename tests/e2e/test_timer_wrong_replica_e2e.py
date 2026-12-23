"""E2E: a timer firing refused because its host is on another replica is not lost.

Two real servers share one database. A real host daemon reaches replica A through a
switchable proxy, and an agent on that host sets a durable one-shot timer with
``sys_timer_set``. Replica A polls its scheduler once an hour, so replica B, polling
every few seconds, claims the firing. B does not hold the host's connection, so the
wake is refused before anything reaches the runner.

The firing is handed back unsent, with a run that says why. Once the host's
connection moves to B, the next try delivers the wake, exactly once.

Excluded from default ``pytest`` runs via ``--ignore=tests/e2e``. Invoke with::

    pytest tests/e2e/test_timer_wrong_replica_e2e.py -v
"""

from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import ServerRunner, server_runner
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    register_inline_agent,
    send_user_message_to_session,
    set_fallback_mock_llm,
)
from tests.e2e.resilience.lab.events import EventLog
from tests.e2e.resilience.lab.proxy import FaultProxy, LoopThread, host_link
from tests.e2e.test_session_timers_e2e import _firings, _model_saw, _tool_output

pytestmark = [pytest.mark.timeout(900, method="signal")]

_REPO = Path(__file__).resolve().parents[2]
# The shortest timer the server saves; shorter ones stay in the runner.
_DURABLE_SECONDS = 120
_REPLY = "Noted the timer."
# A holds the host but stays out of the race to claim; B claims every due firing.
_HOLDER_POLL_SECONDS = 3600
_CLAIMER_POLL_SECONDS = 5


def _base_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL"}}


def _server_config(root: Path, poll_seconds: int) -> list[str]:
    """Write a server config with its own scheduler poll; return the CLI args naming it."""
    root.mkdir(parents=True)
    path = root / "server.yaml"
    path.write_text(json.dumps({"scheduled_task_scheduler": {"poll_seconds": poll_seconds}}))
    return ["--config", str(path)]


def _server_log(stack: ServerRunner) -> str:
    """The server's log without its access lines, which the test's polling floods."""
    return "\n".join(
        line
        for path in sorted((stack.server_home / ".omnigent" / "logs" / "server").glob("*.log"))
        for line in path.read_text(errors="replace").splitlines()
        if "uvicorn.access" not in line
    )


def _runs(client: httpx.Client, timer_id: str) -> list[dict[str, Any]] | None:
    """The timer's run history, or ``None`` once its row is gone."""
    response = client.get(f"/v1/scheduled-tasks/{timer_id}/runs")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    body = response.json()
    return list(body.get("runs") or body.get("data") or [])


def _finished_runs(client: httpx.Client, timer_id: str) -> list[dict[str, Any]] | None:
    runs = _runs(client, timer_id)
    if runs is None:
        return None
    return [run for run in runs if run.get("status") not in {"starting", "running"}]


def test_timer_firing_refused_by_another_replica_is_delivered_once(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    model = f"mock-timer-replica-{uuid.uuid4().hex[:6]}"
    set_fallback_mock_llm(mock_url, model, _REPLY)
    env = {"OMNIGENT_FEATURES": "session_timers", "OMNIGENT_RUNNER_ZYGOTE": "0"}
    timeline = EventLog(tmp_path / "network.jsonl")
    with ExitStack() as resources:
        holder = resources.enter_context(
            server_runner(
                tmp_path / "a",
                server_cwd=_REPO,
                base_env=_base_env(),
                server_env=env,
                server_args=_server_config(tmp_path / "a-config", _HOLDER_POLL_SECONDS),
            )
        )
        claimer = resources.enter_context(
            server_runner(
                tmp_path / "b",
                server_cwd=_REPO,
                base_env=_base_env(),
                server_env=env,
                server_args=_server_config(tmp_path / "b-config", _CLAIMER_POLL_SECONDS),
                database_uri=holder.database_uri,
                artifact_location=holder.artifact_location,
            )
        )
        loop = LoopThread("timer-replica-network")
        loop.start()
        resources.callback(loop.stop)
        proxy = FaultProxy(
            "host", ("127.0.0.1", holder.port), loop=loop, events=timeline, classify=host_link
        )
        proxy.start()
        resources.callback(proxy.stop)
        headers = {
            "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
            "x-omnigent-background-session-titles": "off",
        }
        a = resources.enter_context(
            httpx.Client(base_url=holder.base_url, headers=headers, trust_env=False, timeout=100)
        )
        b = resources.enter_context(
            httpx.Client(base_url=claimer.base_url, headers=headers, trust_env=False, timeout=100)
        )
        holder.host = holder._spawn(
            "host",
            ["-m", "omnigent.host._daemon_entry", "--server", proxy.url],
            holder.runner_home,
            {**env, "OPENAI_API_KEY": "mock-key", "OPENAI_BASE_URL": f"{mock_url}/v1"},
            cwd=_REPO,
        )
        poll_until(lambda: bool(a.get("/v1/hosts").json()["hosts"]), timeout_s=60)
        [host] = a.get("/v1/hosts").json()["hosts"]
        name = register_inline_agent(
            a,
            name=model,
            harness="openai-agents",
            model=model,
            profile="",
            prompt="You set timers with sys_timer_set.",
            mock_llm_base_url=f"{mock_url}/v1",
        )
        created = a.post(
            "/v1/sessions",
            json={
                "agent_id": lookup_agent_id(a, name),
                "host_id": host["host_id"],
                "workspace": str(holder.workspace),
            },
        )
        assert created.is_success, f"create failed: {created.status_code} {created.text}"
        session_id = created.json()["id"]

        call_id = f"call_set_{uuid.uuid4().hex[:8]}"
        configure_mock_llm(
            mock_url,
            [
                {
                    "tool_calls": [
                        {
                            "call_id": call_id,
                            "name": "sys_timer_set",
                            "arguments": json.dumps(
                                {"seconds": _DURABLE_SECONDS, "note": "check the build"}
                            ),
                        }
                    ]
                },
                {"text": "Timer set."},
            ],
            key=model,
            required_tools=["sys_timer_set"],
        )
        send_user_message_to_session(a, session_id=session_id, content="Set the timer.")
        timer = _tool_output(a, session_id, call_id)
        assert (timer["status"], timer["durable"]) == ("scheduled", True), timer
        timer_id = timer["timer_id"]
        fire_at = datetime.fromisoformat(timer["fire_at"]).timestamp()
        timeline.emit("test", "timer_set", timer_id=timer_id, fire_at=fire_at)

        # B claims the firing; it can't reach the host, which is connected to A.
        poll_until(
            lambda: (_finished_runs(b, timer_id) or []) or _runs(b, timer_id) is None,
            timeout_s=fire_at - time.time() + 120,
            interval_s=0.5,
        )
        refused = _finished_runs(b, timer_id)
        timeline.emit("test", "first_claim_finished", runs=refused)
        (tmp_path / "refused_runs.json").write_text(json.dumps(refused, indent=2))
        assert _firings(a, session_id, timer_id) == [], "B reached a host it doesn't hold"

        # The host's connections move to B, as when a replica takes over a host.
        proxy.upstream = ("127.0.0.1", claimer.port)
        proxy.reset({"host.tunnel", "runner.tunnel"})
        poll_until(
            lambda: any(
                h["host_id"] == host["host_id"] for h in b.get("/v1/hosts").json()["hosts"]
            ),
            timeout_s=60,
        )
        timeline.emit("test", "host_moved_to_b")

        deadline = time.monotonic() + 240
        while not _firings(b, session_id, timer_id) and time.monotonic() < deadline:
            time.sleep(0.5)
        assert _firings(b, session_id, timer_id), (
            "the refused firing was never delivered after the host moved to the claiming "
            f"replica; the refused run recorded: {json.dumps(refused)}\n"
            f"--- replica B log tail\n{_server_log(claimer)[-6000:]}"
        )
        poll_until(lambda: _model_saw(mock_url, model, f"timer {timer_id} fired"), timeout_s=60)
        # The refused firing says why it went unsent, rather than that the wake failed.
        assert refused, "the refused firing left no run"
        (run,) = refused
        assert (run["status"], run["error_code"]) == ("skipped", "host_on_another_replica"), run
        # A spent one-shot is deleted, so nothing claims it again; the wake came once.
        poll_until(lambda: _runs(b, timer_id) is None, timeout_s=60)
        time.sleep(_CLAIMER_POLL_SECONDS * 3)
        assert len(_firings(b, session_id, timer_id)) == 1
