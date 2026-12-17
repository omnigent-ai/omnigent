"""E2E: a continued session waiting on an approval gets its automation's occurrences skipped.

A real server, a real host daemon with its runner, and the mock LLM behind them. The
agent asks for approval before each message, so the first message sent to its session
waits on that approval. A continue-mode automation on the same session then comes due
every ten minutes. Each occurrence is recorded ``skipped`` with
``session_awaiting_answer`` and no prompt reaches the session, since nothing can run until
a person answers. Once the approval is answered, the next occurrence is delivered as usual.

The schedule's minimum interval is ten minutes, so the first occurrence is aligned to the
next minute and the test takes about twenty minutes of wall clock.

Run::

    uv run --no-sync pytest tests/e2e/test_scheduled_run_skips_session_awaiting_answer_e2e.py -v
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.operator_agents import operator_agent_store
from tests._helpers.polling import poll_until
from tests.e2e._native_resume_helpers import poll_for_pending_elicitation, resolve_elicitation
from tests.e2e.conftest import configure_mock_llm, lookup_agent_id, reset_mock_llm, upload_agent

_UNFINISHED = {"pending", "scheduled", "starting", "running", "queued"}
_AUTOMATION_REPLY = "Answered the automation."
# A request-phase approval holds the message POST until it is answered. The hold must outlast
# the whole test: a POST that times out drops its approval, which would hide the skips.
_APPROVAL_HOLD_S = 3600.0
_APPROVAL_SURFACE_S = 120.0
# Due within a minute of creation, then the scheduler's poll and the startup.
_FIRST_OCCURRENCE_S = 300.0
# Ten minutes to the next occurrence, plus a poll and the startup.
_LATER_OCCURRENCE_S = 12 * 60.0


def _write_agent(tmp_path: Path) -> Path:
    """An openai-agents agent whose policy asks for approval before every message."""
    agent_dir = tmp_path / "awaiting-answer-agent"
    agent_dir.mkdir()
    (agent_dir / "awaiting-answer-agent.yaml").write_text(
        "name: awaiting-answer-agent\n"
        "executor:\n"
        "  harness: openai-agents\n"
        "  model: gpt-4o\n"
        "prompt: You are a terse test assistant.\n"
        "policies:\n"
        "  always_ask_on_input:\n"
        "    type: function\n"
        "    on: [request]\n"
        "    function:\n"
        "      path: omnigent.policies.function.make_fixed_action_callable\n"
        "      arguments:\n"
        "        action: ask\n"
        "        reason: Confirm this message before I process it.\n"
        "        on_phases: [request]\n"
    )
    return agent_dir


def _rule_due_next_minute(now: datetime) -> str:
    """Every ten minutes, from the next whole minute: the schedule's minimum interval."""
    first_minute = (now.minute + 1) % 60
    minutes = sorted({(first_minute + 10 * step) % 60 for step in range(6)})
    return f"FREQ=HOURLY;BYMINUTE={','.join(str(minute) for minute in minutes)}"


def _occurrences(client: httpx.Client, task_id: str) -> list[dict[str, Any]]:
    """The automation's runs, oldest occurrence first."""
    response = client.get(f"/v1/scheduled-tasks/{task_id}/runs", params={"limit": 50})
    response.raise_for_status()
    return sorted(response.json()["runs"], key=lambda run: run["scheduled_at"])


def _wait_for_occurrence(
    client: httpx.Client,
    task_id: str,
    index: int,
    *,
    timeout: float,
    statuses: set[str] | None = None,
) -> dict[str, Any]:
    """The *index*-th occurrence once its status is in *statuses*, or has left the unfinished ones.

    :raises AssertionError: If it does not get there within *timeout* seconds.
    """
    deadline = time.monotonic() + timeout
    runs: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        runs = _occurrences(client, task_id)
        if len(runs) > index:
            status = runs[index]["status"]
            if (status in statuses) if statuses is not None else (status not in _UNFINISHED):
                return runs[index]
        time.sleep(3)
    raise AssertionError(
        f"occurrence {index} of the automation did not get there within {timeout}s: "
        f"{[(run['status'], run.get('error_code')) for run in runs]}"
    )


def _items_mentioning(client: httpx.Client, session_id: str, marker: str) -> list[dict[str, Any]]:
    """The session's items that carry *marker*, which only the automation's prompt does."""
    response = client.get(f"/v1/sessions/{session_id}/items?limit=200")
    response.raise_for_status()
    return [item for item in response.json().get("data", []) if marker in json.dumps(item)]


def _pending_elicitation_ids(client: httpx.Client, session_id: str) -> list[str]:
    response = client.get(f"/v1/sessions/{session_id}")
    response.raise_for_status()
    pending = response.json().get("pending_elicitations") or []
    return [str(elicitation["elicitation_id"]) for elicitation in pending]


def _post_message_in_background(
    client: httpx.Client, session_id: str, text: str
) -> tuple[threading.Thread, dict[str, Any]]:
    """Send a user message on its own thread, since its approval holds the post until answered.

    :returns: The thread, and the outcome it fills in: the HTTP status, or the error.
    """
    outcome: dict[str, Any] = {}
    body = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }

    def post() -> None:
        try:
            response = client.post(
                f"/v1/sessions/{session_id}/events", json=body, timeout=_APPROVAL_HOLD_S
            )
            outcome["status"] = response.status_code
        except httpx.HTTPError as error:
            outcome["error"] = error

    thread = threading.Thread(target=post, daemon=True)
    thread.start()
    return thread, outcome


@pytest.mark.timeout(1800)
def test_occurrences_wait_while_the_session_awaits_an_answer_then_run_once_it_is_answered(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    server_root = tmp_path / "server"
    with (
        isolated_local_server(server_root) as base_url,
        # The policy's function path is operator-authored, which needs the server's local stores.
        operator_agent_store(
            base_url, f"sqlite:///{server_root / 'chat.db'}", server_root / "artifacts"
        ),
        httpx.Client(base_url=base_url, timeout=60.0, trust_env=False) as http_client,
    ):
        with isolated_host(
            tmp_path / "host",
            base_url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=90),
        ) as host:
            _run_through_an_unanswered_approval(
                http_client, host.host_id, tmp_path, mock_llm_server_url
            )


def _run_through_an_unanswered_approval(
    http_client: httpx.Client, host_id: str, tmp_path: Path, mock_llm_url: str
) -> None:
    # A function-path policy is operator-authored, as the ask-demo fixture is.
    agent_name = upload_agent(http_client, _write_agent(tmp_path), operator_authored=True)
    agent_id = lookup_agent_id(http_client, agent_name)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reset_mock_llm(mock_llm_url)
    configure_mock_llm(
        mock_llm_url,
        [{"text": "Answered the first message."}, {"text": _AUTOMATION_REPLY}],
    )
    created_session = http_client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_id,
            "host_id": host_id,
            "workspace": str(workspace),
            "title": "awaiting-answer",
        },
    )
    assert created_session.status_code in (200, 201), created_session.text
    session_id = created_session.json()["id"]

    # The first message waits on an approval before the automation exists.
    first_post, first_outcome = _post_message_in_background(
        http_client, session_id, "First message, please wait."
    )
    approval_id = str(
        poll_for_pending_elicitation(
            http_client, conversation_id=session_id, timeout=_APPROVAL_SURFACE_S
        )["elicitation_id"]
    )

    marker = f"automation-{uuid.uuid4().hex[:10]}"
    created_task = http_client.post(
        "/v1/scheduled-tasks",
        json={
            "name": f"awaiting-answer-{uuid.uuid4().hex[:8]}",
            "prompt": f"automation run {marker}: say hello",
            "rrule": _rule_due_next_minute(datetime.now(UTC)),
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

    # The first occurrence: on main it is delivered behind the approval, not skipped.
    first = _wait_for_occurrence(http_client, task_id, 0, timeout=_FIRST_OCCURRENCE_S)
    assert (first["status"], first["error_code"]) == ("skipped", "session_awaiting_answer"), (
        f"the occurrence came due behind an unanswered approval and was not skipped: {first}"
    )
    assert _items_mentioning(http_client, session_id, marker) == []

    second = _wait_for_occurrence(http_client, task_id, 1, timeout=_LATER_OCCURRENCE_S)
    assert (second["status"], second["error_code"]) == ("skipped", "session_awaiting_answer"), (
        f"a later occurrence was not skipped while the approval stayed unanswered: {second}"
    )
    assert _items_mentioning(http_client, session_id, marker) == []
    assert _pending_elicitation_ids(http_client, session_id) == [approval_id]

    resolve_elicitation(http_client, conversation_id=session_id, elicitation_id=approval_id)
    first_post.join(timeout=120)
    assert not first_post.is_alive(), "the first message's post never returned after the answer"
    assert "error" not in first_outcome, first_outcome

    # The next occurrence is delivered: it starts, its prompt reaches the session, and it
    # asks for its own approval, which holds that run until it is answered.
    third = _wait_for_occurrence(
        http_client,
        task_id,
        2,
        timeout=_LATER_OCCURRENCE_S,
        statuses={"running", "succeeded"},
    )
    assert third["error_code"] is None, f"the occurrence after the answer failed: {third}"
    poll_until(lambda: _items_mentioning(http_client, session_id, marker), timeout_s=120)
    # The agent answers the delivered prompt, and its run succeeds.
    poll_until(
        lambda: _items_mentioning(http_client, session_id, _AUTOMATION_REPLY), timeout_s=300
    )
    settled = _wait_for_occurrence(http_client, task_id, 2, timeout=300)
    assert settled["status"] == "succeeded", f"the delivered occurrence did not succeed: {settled}"
