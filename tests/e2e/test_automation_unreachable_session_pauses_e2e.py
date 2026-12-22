"""E2E: an automation whose session can't be reached run after run pauses itself.

A real server with ``serving_capacity`` on (``automation_auto_pause`` follows it),
a real host daemon started as ``python -m omnigent host`` and the runner it
launches, with the mock LLM behind it. An automation continues one session on
that host. A first "Run now" delivers its prompt. Then the host stops for good,
as a laptop that went away does, and every later run fails to start
(``launch_failed``): no runner can be reached or woken for the session.

Ten failures in a row right after the host stops leave the automation active:
a short outage, such as a laptop asleep, never pauses it. The test then moves the
host's last-seen time back two days in the server's database, as if it had been
gone that long, since waiting out the default 24 hours isn't practical. Without
auto-pause the automation stays active and every occurrence keeps failing the
same way, forever. With it, the next failure pauses the automation and records
why, as ``session_unreachable_paused``. Resuming clears the streak: the next
failure leaves it active.

Run::

    uv run --no-sync pytest tests/e2e/test_automation_unreachable_session_pauses_e2e.py -v
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.compat import runner_executable
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server, terminate_process
from tests._helpers.polling import poll_until
from tests._helpers.session import bundle_files, post_session_bundle

# Older servers keep firing; the pause is new server behavior.
pytestmark = pytest.mark.min_server_version("0.27.0")

# The failures in a row that pause the automation, once its host has been gone a day.
_PAUSE_AFTER = 10
# Runs fired after the host is moved two days back; more than enough to pause it.
_MAX_LATER_RUNS = 3
_TWO_DAYS_S = 2 * 24 * 60 * 60
_RUN_TIMEOUT_S = 120.0
# Start the server as an installed deployment does, through ``python -m omnigent``.
_SERVER_BOOTSTRAP = "import runpy\n\nrunpy.run_module('omnigent', run_name='__main__')\n"
_SERVER_ENV = {"OMNIGENT_FEATURES": "serving_capacity"}


def _agent_bundle(mock_url: str) -> bytes:
    spec = {
        "name": "unreachable-automation-agent",
        "prompt": "You are a terse test assistant.",
        "executor": {
            "harness": "openai-agents",
            "model": "gpt-5.4",
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_url}/v1"},
        },
    }
    return bundle_files({"unreachable-automation-agent.yaml": yaml.safe_dump(spec).encode()})


def _task(client: httpx.Client, task_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/scheduled-tasks/{task_id}")
    response.raise_for_status()
    return response.json()


def _run_now(client: httpx.Client, task_id: str) -> dict[str, Any]:
    """Fire the automation and return its run once it has finished."""
    response = client.post(f"/v1/scheduled-tasks/{task_id}/run")
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    found: list[dict[str, Any]] = []

    def finished() -> bool:
        runs = client.get(f"/v1/scheduled-tasks/{task_id}/runs", params={"limit": 50})
        runs.raise_for_status()
        run = next((row for row in runs.json()["runs"] if row["id"] == run_id), None)
        if run is not None and run["status"] in {"succeeded", "failed", "skipped"}:
            found.append(run)
            return True
        return False

    poll_until(finished, timeout_s=_RUN_TIMEOUT_S)
    return found[-1]


@pytest.mark.timeout(600)
def test_automation_pauses_after_its_session_is_unreachable_ten_runs_in_a_row(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with (
        isolated_local_server(
            tmp_path / "server", bootstrap=_SERVER_BOOTSTRAP, env=_SERVER_ENV
        ) as base_url,
        httpx.Client(
            base_url=base_url,
            timeout=60.0,
            trust_env=False,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
        isolated_host(
            tmp_path / "host",
            base_url,
            command=[
                runner_executable(),
                *("-m", "omnigent", "host", "--server", base_url),
                *("--no-open", "--non-interactive"),
            ],
            ready=lambda host: host.wait_online(client, timeout=90),
        ) as host,
    ):
        created = post_session_bundle(
            client.post,
            "/v1/sessions",
            _agent_bundle(mock_llm_server_url),
            metadata={"host_id": host.host_id, "workspace": str(workspace)},
        )
        assert created.status_code in {200, 201}, created.text
        session_id = str(created.json()["session_id"])
        agent_id = client.get(f"/v1/sessions/{session_id}").json()["agent_id"]
        task = client.post(
            "/v1/scheduled-tasks",
            json={
                "name": f"unreachable-{uuid.uuid4().hex[:8]}",
                "prompt": "automation run: say hello",
                # Due once a year, so only "Run now" fires it during the test.
                "rrule": "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=1;BYHOUR=0;BYMINUTE=0",
                "timezone": "UTC",
                "agent_id": agent_id,
                "session_mode": "continue",
                "session_id": session_id,
            },
        )
        assert task.status_code == 200, task.text
        task_id = task.json()["id"]

        # Positive control: the automation reaches its session while the host is up.
        first = _run_now(client, task_id)
        assert first["status"] == "succeeded", first

        # The host goes away for good; its session's runner goes with it.
        terminate_process(host.proc)
        poll_until(
            lambda: all(
                row.get("status") != "online"
                for row in client.get("/v1/hosts").json().get("hosts", [])
                if row.get("host_id") == host.host_id
            ),
            timeout_s=60,
        )
        # Runs are ordered by the second they were requested in, so the failures
        # start a second after the delivered run, which would otherwise share one.
        poll_until(lambda: time.time() >= first["scheduled_at"] + 1, timeout_s=5)

        # A short outage: ten failures in a row leave the automation active.
        failed = [_run_now(client, task_id) for _ in range(_PAUSE_AFTER)]
        summary = [(run["error_code"], run.get("error_detail")) for run in failed]
        assert all(run["status"] == "failed" for run in failed), summary
        assert all(run["error_code"] == "launch_failed" for run in failed), summary
        assert _task(client, task_id)["state"] == "active", (
            f"a host gone for minutes paused the automation: {summary}"
        )

        # As if the host had been gone two days: move its last-seen time back.
        with sqlite3.connect(tmp_path / "server" / "chat.db") as db:
            moved = db.execute("UPDATE hosts SET updated_at = updated_at - ?", (_TWO_DAYS_S,))
            assert moved.rowcount == 1
        later: list[dict[str, Any]] = []
        while len(later) < _MAX_LATER_RUNS and _task(client, task_id)["state"] == "active":
            run = _run_now(client, task_id)
            assert run["status"] == "failed", run
            later.append(run)
        summary = [(run["error_code"], run.get("error_detail")) for run in later]
        print(f"runs once the host has been gone two days, oldest first: {summary}")

        state = _task(client, task_id)["state"]
        assert state == "paused", (
            f"the automation is still {state!r} after {_PAUSE_AFTER + len(later)} runs in a "
            f"row failed to reach a session whose host has been gone two days: {summary}"
        )
        assert len(later) == 1, summary
        last = later[-1]
        assert last["error_code"] == "session_unreachable_paused", summary
        assert "paused" in (last.get("error_detail") or ""), summary
        assert "offline" in (last.get("error_detail") or ""), summary

        # Resuming clears the streak: the next failure doesn't pause it again.
        resumed = client.patch(f"/v1/scheduled-tasks/{task_id}", json={"state": "active"})
        assert resumed.status_code == 200, resumed.text
        again = _run_now(client, task_id)
        assert again["status"] == "failed" and again["error_code"] == "launch_failed", again
        assert _task(client, task_id)["state"] == "active"
