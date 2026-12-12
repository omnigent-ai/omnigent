"""E2E: a scheduled run whose launch the session store throttles is deferred, not lost.

A real server with ``serving_capacity`` on (deferred starts among its behaviors), a real
host daemon and the runners it launches, with the mock LLM behind them. A bootstrap fault
stands in for the store's backend refusing a call for load, as a throttled managed store
does: once the test arms it, the next call to one store write raises an error marked
``dependency_throttled`` ("TEMPORARILY_UNAVAILABLE: Too many requests"), and later calls go
through.

- A ``new`` task fired while its session create is throttled never started, so it must be
  deferred and run once, not recorded as ``session_create_failed`` and dropped.
- A ``continue`` task fired while the write that stamps its run on the session is throttled
  must likewise be deferred, and deliver its prompt to that session once.

The tasks keep the default of no retries.

Run::

    uv run --no-sync pytest tests/e2e/test_scheduled_run_throttled_launch_e2e.py -v
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e.conftest import lookup_agent_id, upload_agent

pytestmark = pytest.mark.min_server_version("0.26.0")

_REPO = Path(__file__).resolve().parents[2]
_PROMPT = "automation run: say hello"
# How long a throttled run may take to start and finish: a deferred try is due 15-30 s later.
_SETTLE_S = 150.0
_UNFINISHED = {"pending", "scheduled", "starting", "running", "queued"}
# Installed before the CLI starts. Each store write throttles once per arming file.
_THROTTLE_BOOTSTRAP = """
import os
from pathlib import Path

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


class _StoreThrottled(RuntimeError):
    \"\"\"What a store raises when its backend refuses a call for load.\"\"\"

    dependency_throttled = True


def _throttle_once(name, arm_file):
    original = getattr(SqlAlchemyConversationStore, name)

    def throttled(self, *args, **kwargs):
        try:
            os.unlink(arm_file)
        except FileNotFoundError:
            return original(self, *args, **kwargs)
        Path(arm_file + ".fired").write_text("1")
        raise _StoreThrottled("TEMPORARILY_UNAVAILABLE: Too many requests")

    setattr(SqlAlchemyConversationStore, name, throttled)


_throttle_once("create_conversation", os.environ["E2E_THROTTLE_CREATE"])
_throttle_once("update_scheduled_run_label", os.environ["E2E_THROTTLE_RUN_LABEL"])

from omnigent.cli import main

main()
"""


def _write_agent(tmp_path: Path) -> Path:
    """An openai-agents agent the host's runners serve from the mock LLM."""
    agent_dir = tmp_path / "throttled-automation-agent"
    agent_dir.mkdir()
    (agent_dir / "throttled-automation-agent.yaml").write_text(
        "name: throttled-automation-agent\n"
        "executor:\n"
        "  harness: openai-agents\n"
        "  model: gpt-5.4\n"
        "prompt: You are a terse test assistant.\n"
    )
    return agent_dir


def _runs(client: httpx.Client, task_id: str) -> list[dict]:
    response = client.get(f"/v1/scheduled-tasks/{task_id}/runs", params={"limit": 50})
    response.raise_for_status()
    return response.json()["runs"]


def _prompts_sent(client: httpx.Client, session_id: str) -> int:
    """Count the automation prompts the session has received."""
    response = client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": 1000, "order": "desc"}
    )
    response.raise_for_status()
    return sum(
        1
        for item in response.json()["data"]
        if item.get("type") == "message"
        and item.get("role") == "user"
        and _PROMPT in json.dumps(item.get("content"))
    )


def _run_now_and_settle(client: httpx.Client, task_id: str, baseline: set[str]) -> list[dict]:
    """Fire the task, then wait until its new attempts settle with a success, or give up."""
    client.post(f"/v1/scheduled-tasks/{task_id}/run").raise_for_status()
    fired_at = time.monotonic()
    attempts: list[dict] = []
    while time.monotonic() < fired_at + _SETTLE_S:
        attempts = [run for run in _runs(client, task_id) if run["id"] not in baseline]
        settled = attempts and not any(run["status"] in _UNFINISHED for run in attempts)
        if settled and any(run["status"] == "succeeded" for run in attempts):
            break
        # A deferred try is due within 30 s; past that, an attempt with none left is lost.
        if settled and time.monotonic() > fired_at + 45:
            break
        time.sleep(2)
    return attempts


def _summary(attempts: list[dict]) -> list[dict]:
    keys = ("status", "error_code", "retry_attempt", "conversation_id")
    return [{key: run.get(key) for key in keys} for run in attempts]


def _create_task(client: httpx.Client, agent_id: str, host_id: str, workspace: Path, **extra):
    created = client.post(
        "/v1/scheduled-tasks",
        json={
            "name": f"throttled-{uuid.uuid4().hex[:8]}",
            "prompt": _PROMPT,
            # Due once a year, so only "Run now" fires it during the test.
            "rrule": "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=1;BYHOUR=0;BYMINUTE=0",
            "agent_id": agent_id,
            "host_id": host_id,
            "workspace": str(workspace),
            **extra,
        },
    )
    assert created.status_code == 200, created.text
    return created.json()["id"]


def _stack(tmp_path: Path, mock_llm_url: str):
    """The server env and arming files for one test."""
    arm_create = tmp_path / "throttle-create"
    arm_label = tmp_path / "throttle-run-label"
    env = {
        "OMNIGENT_FEATURES": "serving_capacity",
        "E2E_THROTTLE_CREATE": str(arm_create),
        "E2E_THROTTLE_RUN_LABEL": str(arm_label),
    }
    host_env = {"OPENAI_BASE_URL": f"{mock_llm_url}/v1", "OPENAI_API_KEY": "mock-key"}
    return env, host_env, arm_create, arm_label


def _assert_deferred_once(attempts: list[dict], fired: Path) -> None:
    summary = _summary(attempts)
    print(f"attempts newest first: {summary}")
    assert fired.exists(), f"the armed store write never ran, so the test didn't run: {summary}"
    assert any(run["status"] == "failed" for run in attempts), (
        f"the throttle never stopped a startup, so the scenario didn't run: {summary}"
    )
    failures = []
    if not any(run["status"] == "succeeded" for run in attempts):
        failures.append("the run fired while the store was throttled never ran")
    elif [run["status"] for run in attempts].count("succeeded") != 1:
        failures.append("the run ran more than once")
    codes = {run["error_code"] for run in attempts if run["status"] == "failed"}
    if codes != {"rate_limited"}:
        failures.append(f"throttled tries were recorded as {sorted(codes)}, not deferred")
    assert not failures, "; ".join(failures) + f": {summary}"


@pytest.mark.timeout(420)
def test_a_run_whose_session_create_is_throttled_is_deferred_and_runs_once(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    env, host_env, arm_create, _ = _stack(tmp_path, mock_llm_server_url)
    with (
        isolated_local_server(
            tmp_path / "server", bootstrap=_THROTTLE_BOOTSTRAP, env=env, cwd=_REPO
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=60.0, trust_env=False) as client,
        isolated_host(
            tmp_path / "host",
            base_url,
            env=host_env,
            ready=lambda host: host.wait_online(client, timeout=90),
        ) as host,
    ):
        agent_id = lookup_agent_id(client, upload_agent(client, _write_agent(tmp_path)))
        (tmp_path / "workspace").mkdir()
        task_id = _create_task(client, agent_id, host.host_id, tmp_path / "workspace")

        # Positive control: the automation runs when nothing is throttled.
        client.post(f"/v1/scheduled-tasks/{task_id}/run").raise_for_status()
        poll_until(lambda: _runs(client, task_id)[0]["status"] == "succeeded", timeout_s=180)
        baseline = {run["id"] for run in _runs(client, task_id)}

        arm_create.write_text("1")
        attempts = _run_now_and_settle(client, task_id, baseline)
        _assert_deferred_once(attempts, Path(f"{arm_create}.fired"))
        # The throttled try created no session, and the run's own session got the prompt once.
        succeeded = next(run for run in attempts if run["status"] == "succeeded")
        failed = [run for run in attempts if run["status"] == "failed"]
        assert all(run.get("conversation_id") is None for run in failed), _summary(attempts)
        assert _prompts_sent(client, succeeded["conversation_id"]) == 1


@pytest.mark.timeout(480)
def test_a_continued_run_whose_run_stamp_is_throttled_is_deferred_and_delivers_once(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    env, host_env, _, arm_label = _stack(tmp_path, mock_llm_server_url)
    with (
        isolated_local_server(
            tmp_path / "server", bootstrap=_THROTTLE_BOOTSTRAP, env=env, cwd=_REPO
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=60.0, trust_env=False) as client,
        isolated_host(
            tmp_path / "host",
            base_url,
            env=host_env,
            ready=lambda host: host.wait_online(client, timeout=90),
        ) as host,
    ):
        agent_id = lookup_agent_id(client, upload_agent(client, _write_agent(tmp_path)))
        (tmp_path / "workspace").mkdir()
        task_id = _create_task(
            client, agent_id, host.host_id, tmp_path / "workspace", session_mode="continue"
        )

        # Positive control: the first run starts the session the task then continues.
        client.post(f"/v1/scheduled-tasks/{task_id}/run").raise_for_status()
        poll_until(lambda: _runs(client, task_id)[0]["status"] == "succeeded", timeout_s=180)
        first = _runs(client, task_id)[0]
        session_id = first["conversation_id"]
        assert session_id, f"the first run recorded no session: {_summary([first])}"
        baseline = {run["id"] for run in _runs(client, task_id)}

        arm_label.write_text("1")
        attempts = _run_now_and_settle(client, task_id, baseline)
        _assert_deferred_once(attempts, Path(f"{arm_label}.fired"))
        # The prompt reached the continued session once more, for twice in all.
        succeeded = next(run for run in attempts if run["status"] == "succeeded")
        assert succeeded["conversation_id"] == session_id, _summary(attempts)
        assert _prompts_sent(client, session_id) == 2
