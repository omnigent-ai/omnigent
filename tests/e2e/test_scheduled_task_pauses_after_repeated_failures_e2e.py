"""E2E: an automation whose continued session keeps failing to authenticate gets paused.

A real server, a real host daemon with its runner, and the mock LLM behind them. The
session's first turn succeeds; after that the model rejects every request with ``401
Invalid Token``, as a gateway does once its token is no longer accepted. A continue-mode
automation on that session is run again and again. Each run delivers its prompt, and
each turn it starts fails the same way. After five failed turns in a row the next run
pauses the automation instead of sending another prompt, and its failure reaches the
owner's automation Inbox once, saying why and how to resume.

The server turns the pause on (``OMNIGENT_SCHEDULED_FAILURE_PAUSE=1``) and sets
``OMNIGENT_SCHEDULED_FAILURE_PAUSE_SECONDS=0``, so the streak need not
span the production hour, and the runs are started with Run now rather than waiting
ten minutes for each occurrence.

Run::

    uv run --no-sync pytest tests/e2e/test_scheduled_task_pauses_after_repeated_failures_e2e.py -v
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    poll_session_until_terminal,
    reset_mock_llm,
    send_user_message_to_session,
    upload_agent,
)

_UNFINISHED = {"pending", "scheduled", "starting", "running", "queued"}
# Five failed turns pause the automation on the run after them; the extra attempts
# detect an automation that keeps delivering instead.
_FAILED_TURNS_BEFORE_PAUSE = 5
_RUNS = _FAILED_TURNS_BEFORE_PAUSE + 2
_RUN_TIMEOUT_S = 180.0


def _write_agent(tmp_path: Path) -> Path:
    agent_dir = tmp_path / "failing-auth-agent"
    agent_dir.mkdir()
    (agent_dir / "failing-auth-agent.yaml").write_text(
        "name: failing-auth-agent\n"
        "executor:\n"
        "  harness: openai-agents\n"
        "  model: gpt-4o\n"
        "prompt: You are a terse test assistant.\n"
    )
    return agent_dir


def _runs(client: httpx.Client, task_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/v1/scheduled-tasks/{task_id}/runs", params={"limit": 50})
    response.raise_for_status()
    return sorted(response.json()["runs"], key=lambda run: (run["scheduled_at"], run["id"]))


def _session(client: httpx.Client, session_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/sessions/{session_id}")
    response.raise_for_status()
    return response.json()


def _run_now_and_settle(client: httpx.Client, task_id: str, index: int) -> dict[str, Any]:
    """Start the *index*-th run with Run now and return it once it is no longer unfinished."""
    response = client.post(f"/v1/scheduled-tasks/{task_id}/run")
    assert response.status_code == 202, response.text
    deadline = time.monotonic() + _RUN_TIMEOUT_S
    runs: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        runs = _runs(client, task_id)
        if len(runs) > index and runs[index]["status"] not in _UNFINISHED:
            return runs[index]
        time.sleep(1)
    outcomes = [(run["status"], run.get("error_code")) for run in runs]
    raise AssertionError(f"run {index} did not finish: {outcomes}")


def _wait_for_failed_turn(client: httpx.Client, session_id: str, failures: int) -> None:
    """Wait until the session has *failures* turns that failed on the rejected token."""
    seen: dict[str, Any] = {}

    def failed() -> bool:
        session = _session(client, session_id)
        items = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
        items.raise_for_status()
        errors = [
            item
            for item in items.json()["data"]
            if item.get("type") == "error" and "invalid token" in str(item).lower()
        ]
        seen.update(session=session.get("status"), errors=len(errors))
        return (
            session.get("status") == "failed"
            and "invalid token" in str(session.get("last_task_error")).lower()
            and len(errors) == failures
        )

    try:
        poll_until(failed, timeout_s=_RUN_TIMEOUT_S, interval_s=1)
    except AssertionError as error:
        raise AssertionError(f"turn {failures} did not fail on the token: {seen}") from error


@pytest.mark.timeout(1500)
def test_automation_pauses_and_tells_its_owner_after_repeated_auth_failures(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    with (
        isolated_local_server(
            tmp_path / "server",
            env={
                "OMNIGENT_SCHEDULED_FAILURE_PAUSE": "1",
                "OMNIGENT_SCHEDULED_FAILURE_PAUSE_SECONDS": "0",
            },
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=60.0, trust_env=False) as http_client,
        isolated_host(
            tmp_path / "host",
            base_url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=90),
        ) as host,
    ):
        _run_until_paused(http_client, host.host_id, tmp_path, mock_llm_server_url)


def _run_until_paused(
    http_client: httpx.Client, host_id: str, tmp_path: Path, mock_llm_url: str
) -> None:
    agent_id = lookup_agent_id(http_client, upload_agent(http_client, _write_agent(tmp_path)))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = f"automation-{uuid.uuid4().hex[:10]}"
    reset_mock_llm(mock_llm_url)
    configure_mock_llm(mock_llm_url, [{"text": "Session started."}])
    # Every turn the automation starts is rejected the way an expired gateway token is.
    configure_mock_llm(
        mock_llm_url,
        [{"error": "Invalid Token", "status_code": 401}] * (_RUNS + 2),
        key=marker,
        match=marker,
    )

    created = http_client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "host_id": host_id, "workspace": str(workspace)},
    )
    assert created.status_code in (200, 201), created.text
    session_id = created.json()["id"]
    first = send_user_message_to_session(http_client, session_id=session_id, content="Start.")
    first_turn = poll_session_until_terminal(
        http_client, session_id=session_id, response_id=first, timeout=120
    )
    assert first_turn["status"] == "completed", first_turn

    created_task = http_client.post(
        "/v1/scheduled-tasks",
        json={
            "name": f"failing-auth-{uuid.uuid4().hex[:8]}",
            "prompt": f"automation run {marker}: say hello",
            # Never due during the test: every run is a Run now.
            "rrule": "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=1;BYHOUR=0;BYMINUTE=0",
            "agent_id": agent_id,
            "host_id": host_id,
            "workspace": str(workspace),
            "session_mode": "continue",
            "session_id": session_id,
            "overlap_mode": "allow",
        },
    )
    assert created_task.status_code == 200, created_task.text
    task_id = created_task.json()["id"]

    outcomes: list[tuple[str, str | None]] = []
    for index in range(_RUNS):
        run = _run_now_and_settle(http_client, task_id, index)
        outcomes.append((run["status"], run.get("error_code")))
        if run["status"] != "succeeded":
            break
        # The prompt went in; its turn fails on the rejected token.
        _wait_for_failed_turn(http_client, session_id, failures=index + 1)

    expected = [("succeeded", None)] * _FAILED_TURNS_BEFORE_PAUSE + [
        ("failed", "continued_session_failing")
    ]
    assert outcomes == expected, (
        f"the automation kept delivering into a session whose last {_FAILED_TURNS_BEFORE_PAUSE} "
        f"turns failed with 401 Invalid Token instead of pausing: {outcomes}"
    )
    task = http_client.get(f"/v1/scheduled-tasks/{task_id}").json()
    assert task["state"] == "paused", task

    inbox = http_client.get("/v1/scheduled-tasks/inbox").json()
    entries = [entry for entry in inbox["data"] if entry.get("task_id") == task_id]
    assert [entry["error_code"] for entry in entries] == ["continued_session_failing"], inbox
    # The paused run says why and how to resume.
    paused_run = _runs(http_client, task_id)[_FAILED_TURNS_BEFORE_PAUSE]
    assert "authentication failed" in (paused_run["error_detail"] or ""), paused_run
    assert "resume the automation" in (paused_run["error_detail"] or ""), paused_run
