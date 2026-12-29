"""A Claude SDK session in its automatic mode sets watches and reminders unattended.

Real server, runner and Claude Code CLI through the Omnigent MCP path; scripted model.
A session may run a few watches that way, and the next one asks a person again.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.mock_llm import find_captured_tool_result
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests.e2e._harness_probes import skip_if_harness_cli_missing
from tests.e2e._native_tool_prompts import SERVER_FEATURES, process_env, server_args
from tests.e2e.conftest import (
    configure_mock_llm,
    create_runner_bound_session,
    get_mock_requests,
    register_inline_agent,
    send_user_message_to_session,
)

_WATCH = "mcp__omnigent__sys_watch_set"
_REMINDER = "mcp__omnigent__sys_reminder_set"
# The runner runs host commands for watches only without a sandbox.
_HOST_COMMANDS = {"os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}}}
# The number of watches a session runs before another needs approval.
_UNREVIEWED_WATCHES = 5


def _tool_call(name: str, arguments: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"tool_calls": [{"name": name, "arguments": json.dumps(arguments), "call_id": call_id}]}


def _watch(index: int) -> dict[str, Any]:
    # Its output never changes, so the watch never wakes the session.
    return {"command": f"echo SDK_WATCH_{index}", "interval_seconds": 3600, "ttl_seconds": 600}


def _settle(client: httpx.Client, session_id: str, done: str) -> dict[str, Any]:
    """Wait until the turn ends or stops for approval; return the session snapshot."""
    latest: dict[str, Any] = {}

    def settled() -> bool:
        response = client.get(f"/v1/sessions/{session_id}")
        response.raise_for_status()
        latest.clear()
        latest.update(response.json())
        items = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
        items.raise_for_status()
        return bool(latest.get("pending_elicitations")) or done in json.dumps(items.json())

    poll_until(settled, timeout_s=240)
    return latest


def _prompts(snapshot: dict[str, Any]) -> list[str]:
    return [json.dumps(prompt)[:400] for prompt in snapshot.get("pending_elicitations") or []]


@pytest.fixture
def stack(tmp_path: Path, mock_llm_server_url: str) -> Iterator[tuple[httpx.Client, str]]:
    """A server with one-time reminders on, and its runner; yields a client and the runner id."""
    skip_if_harness_cli_missing("claude-sdk")
    with server_runner(
        tmp_path / "stack",
        base_env=process_env(),
        server_env=SERVER_FEATURES,
        server_args=server_args(tmp_path, mock_llm_server_url),
    ) as running:
        running.start_runner()
        with httpx.Client(base_url=running.base_url, timeout=60, trust_env=False) as client:
            yield client, running.runner_id


@pytest.mark.timeout(600)
def test_claude_sdk_auto_session_runs_its_watches_and_reminders_unattended(
    stack: tuple[httpx.Client, str],
    mock_llm_server_url: str,
) -> None:
    http_client, live_runner_id = stack
    model = f"mock-wakeups-{uuid.uuid4().hex[:6]}"
    agent = register_inline_agent(
        http_client,
        name=f"sdk-wakeups-{uuid.uuid4().hex[:6]}",
        harness="claude-sdk",
        model=model,
        profile="",
        prompt="Set the watches and reminders you are asked to.",
        mock_llm_base_url=mock_llm_server_url,
        extra_config=_HOST_COMMANDS,
    )
    run = uuid.uuid4().hex[:8]

    # One more watch than runs unattended, one tool call per model request.
    watch_marker = f"SDK_WATCHES_{run}"
    watch_calls = [f"toolu_watch_{run}_{index}" for index in range(_UNREVIEWED_WATCHES + 1)]
    configure_mock_llm(
        mock_llm_server_url,
        [_tool_call(_WATCH, _watch(index), call) for index, call in enumerate(watch_calls)]
        + [{"text": f"{watch_marker}_DONE"}],
        match=watch_marker,
        required_tools=[_WATCH],
    )
    reminder_marker = f"SDK_REMINDER_{run}"
    reminder_call = f"toolu_reminder_{run}"
    configure_mock_llm(
        mock_llm_server_url,
        [
            _tool_call(
                _REMINDER,
                {"message": "Check the deploy.", "delay_seconds": 3600, "title": "Deploy"},
                reminder_call,
            ),
            {"text": f"{reminder_marker}_DONE"},
        ],
        match=reminder_marker,
        required_tools=[_REMINDER],
    )

    watcher = create_runner_bound_session(http_client, agent_name=agent, runner_id=live_runner_id)
    send_user_message_to_session(http_client, session_id=watcher, content=watch_marker)
    reminder = create_runner_bound_session(http_client, agent_name=agent, runner_id=live_runner_id)
    send_user_message_to_session(http_client, session_id=reminder, content=reminder_marker)

    watch_snapshot = _settle(http_client, watcher, f"{watch_marker}_DONE")
    reminder_snapshot = _settle(http_client, reminder, f"{reminder_marker}_DONE")
    requests = get_mock_requests(mock_llm_server_url)
    watch_results = [find_captured_tool_result(requests, call) or "" for call in watch_calls]
    reminder_result = find_captured_tool_result(requests, reminder_call) or ""
    # Positive evidence the real path ran: the CLI asked for the scripted calls.
    assert any(watch_marker in json.dumps(r) for r in requests), "the watch turn never ran"
    assert any(reminder_marker in json.dumps(r) for r in requests), "the reminder turn never ran"

    watch_prompts = _prompts(watch_snapshot)
    observed = {
        "watches_started": sum("watch_id" in r and "watching" in r for r in watch_results),
        "watch_prompts": len(watch_prompts),
        "prompt_names_the_running_watches": any(
            f"already runs {_UNREVIEWED_WATCHES} watchers" in p for p in watch_prompts
        ),
        "reminder_prompts": _prompts(reminder_snapshot),
        "reminder_set": "scheduled_task_id" in reminder_result or "sched_" in reminder_result,
    }
    assert observed == {
        "watches_started": _UNREVIEWED_WATCHES,
        "watch_prompts": 1,
        "prompt_names_the_running_watches": True,
        "reminder_prompts": [],
        "reminder_set": True,
    }, (
        f"watch prompts: {watch_prompts}; watch results: "
        f"{[r[:200] for r in watch_results]}; reminder result: {reminder_result[:400]}"
    )
