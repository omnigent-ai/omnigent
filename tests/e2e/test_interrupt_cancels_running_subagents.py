"""E2E: interrupting a parent session must also stop the sub-agents it started.

Invoke with::

    pytest tests/e2e/test_interrupt_cancels_running_subagents.py -v
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid

import httpx
import pytest

from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    configure_mock_llm,
    create_runner_bound_session,
    get_mock_message_requests,
    register_inline_agent,
    reset_mock_llm,
    send_user_message_to_session,
)

pytestmark = pytest.mark.timeout(300, method="signal")

_CHILD_REPLY = "Research complete: scan findings."
_WAKE_REPLY = "Parent resumed after the researcher finished."
_CHILD_CANCEL_WINDOW_S = 15.0
_WAKE_WINDOW_S = 20.0


def _session_status(http_client: httpx.Client, session_id: str) -> str | None:
    resp = http_client.get(f"/v1/sessions/{session_id}")
    resp.raise_for_status()
    return resp.json().get("status")


def _child_session_ids(http_client: httpx.Client, parent_id: str) -> list[str]:
    resp = http_client.get(f"/v1/sessions/{parent_id}/child_sessions", params={"limit": 20})
    resp.raise_for_status()
    return [child["id"] for child in resp.json()["data"]]


def _agent_turn_requests(mock_url: str, model: str) -> int:
    requests = get_mock_message_requests(mock_url, key=model)
    return sum(1 for request in requests if request["body"].get("tools"))


def _release_gate(mock_url: str, gate: str) -> bool:
    resp = httpx.post(
        f"{mock_url}/gate/release", params={"gate": gate}, timeout=5.0, trust_env=False
    )
    resp.raise_for_status()
    return bool(resp.json().get("released"))


def test_parent_interrupt_stops_running_subagent_and_its_wake(
    http_client: httpx.Client,
    live_runner_id: str,
    mock_llm_server_url: str,
) -> None:
    """An accepted interrupt cancels the live child; its completion must not wake the parent."""
    uid = uuid.uuid4().hex[:6]
    parent_model = f"mock-interrupt-parent-{uid}"
    child_model = f"mock-interrupt-child-{uid}"
    parent_gate = f"parent-hold-{uid}"
    child_gate = f"child-work-{uid}"
    auth = {"type": "api_key", "api_key": "mock-key", "base_url": mock_llm_server_url}

    reset_mock_llm(mock_llm_server_url)
    parent_name = register_inline_agent(
        http_client,
        name=f"interrupt-parent-{uid}",
        harness="claude-sdk",
        model=parent_model,
        profile="",
        prompt="You are an orchestrator. Send long research work to the researcher sub-agent.",
        mock_llm_base_url=mock_llm_server_url,
        extra_config={
            "tools": {
                "researcher": {
                    "type": "agent",
                    "description": "Researcher sub-agent that scans the codebase.",
                    "executor": {"harness": "claude-sdk", "model": child_model, "auth": auth},
                    "prompt": "You are the researcher.",
                },
            },
        },
    )
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call_dispatch_{uid}",
                        "name": "mcp__omnigent__sys_session_send",
                        "arguments": json.dumps(
                            {
                                "agent": "researcher",
                                "title": "scan",
                                "args": "Scan the whole codebase and report findings.",
                            }
                        ),
                    }
                ]
            },
            {"text": "Researcher dispatched; waiting.", "block": True, "gate": parent_gate},
            {"text": _WAKE_REPLY},
        ],
        key=parent_model,
        required_tools=["mcp__omnigent__sys_session_send"],
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": _CHILD_REPLY, "block": True, "gate": child_gate}],
        key=child_model,
        required_tools=["mcp__omnigent__sys_read_inbox"],
    )

    parent_id = create_runner_bound_session(
        http_client, agent_name=parent_name, runner_id=live_runner_id
    )
    try:
        send_user_message_to_session(
            http_client,
            session_id=parent_id,
            content="Ask the researcher sub-agent to scan the whole codebase and report back.",
        )
        poll_until(
            lambda: (
                _agent_turn_requests(mock_llm_server_url, child_model) >= 1
                and _agent_turn_requests(mock_llm_server_url, parent_model) >= 2
            ),
            timeout_s=120.0,
        )
        child_ids = _child_session_ids(http_client, parent_id)
        assert len(child_ids) == 1, f"expected one researcher child, got {child_ids}"
        child_id = child_ids[0]
        assert _session_status(http_client, child_id) == "running"

        parent_requests_before = _agent_turn_requests(mock_llm_server_url, parent_model)
        interrupt = http_client.post(
            f"/v1/sessions/{parent_id}/events", json={"type": "interrupt", "data": {}}
        )
        assert interrupt.status_code == 202, interrupt.text

        deadline = time.monotonic() + _CHILD_CANCEL_WINDOW_S
        child_status = _session_status(http_client, child_id)
        while child_status == "running" and time.monotonic() < deadline:
            time.sleep(0.5)
            child_status = _session_status(http_client, child_id)

        _release_gate(mock_llm_server_url, child_gate)
        deadline = time.monotonic() + _WAKE_WINDOW_S
        parent_requests_after = parent_requests_before
        while time.monotonic() < deadline and parent_requests_after == parent_requests_before:
            time.sleep(0.5)
            parent_requests_after = _agent_turn_requests(mock_llm_server_url, parent_model)

        new_parent_turns = parent_requests_after - parent_requests_before
        assert child_status != "running" and new_parent_turns == 0, (
            f"after an accepted interrupt of parent {parent_id}, sub-agent {child_id} read "
            f"{child_status!r} {_CHILD_CANCEL_WINDOW_S:.0f}s later and its completion started "
            f"{new_parent_turns} new parent model turn(s); expected a stopped sub-agent and none"
        )
    finally:
        for gate in (child_gate, parent_gate):
            with contextlib.suppress(httpx.HTTPError):
                _release_gate(mock_llm_server_url, gate)
