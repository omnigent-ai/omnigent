"""E2E test: Claude SDK executor spawning a sub-agent (mock LLM).

Verifies that the Claude SDK executor can call ``sys_session_send``
(a server-side omnigent tool) through the unified ``call_tool``
callback, and that the sub-agent executes and returns results.

The mock LLM is configured to issue a ``sys_session_send`` tool
call and then summarise the result. The LLM judge is skipped
because verifying review quality requires a real OpenAI key.

Usage::

    pytest tests/e2e/test_claude_coder_subagent.py -v --timeout=180
"""

from __future__ import annotations

import json
import time
import uuid

import httpx
import pytest

from tests._helpers.messages import all_message_text as _extract_all_text
from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    configure_mock_llm,
    create_runner_bound_session,
    get_mock_requests,
    poll_session_until_terminal,
    register_inline_agent,
    release_mock_gate,
    reset_mock_llm,
    send_user_message_to_session,
)

_ACTIVE_STATUSES = {"running", "waiting"}


def test_claude_coder_spawns_reviewer(
    http_client: httpx.Client,
    live_runner_id: str,
    mock_llm_server_url: str,
) -> None:
    """
    The Claude SDK executor spawns a reviewer sub-agent via
    ``sys_session_send`` and collects the result.

    The mock LLM for the parent agent is configured to issue a
    ``sys_session_send`` tool call, then a ``check_sub_agents``
    call, then summarise. The reviewer sub-agent mock returns a
    canned review. The LLM judge is skipped.
    """
    reset_mock_llm(mock_llm_server_url)

    parent_model = f"mock-parent-{uuid.uuid4().hex[:6]}"
    reviewer_model = f"mock-reviewer-{uuid.uuid4().hex[:6]}"

    # Register parent agent with reviewer sub-agent.
    agent_name = register_inline_agent(
        http_client,
        name=f"coder-subagent-{uuid.uuid4().hex[:6]}",
        harness="claude-sdk",
        model=parent_model,
        profile="",
        prompt=(
            "You are a coding assistant. You have a sub-agent called 'reviewer' that reviews code."
        ),
        mock_llm_base_url=mock_llm_server_url,
        extra_config={
            "tools": {
                "reviewer": {
                    "type": "agent",
                    "description": "Reviews code for bugs and quality.",
                    "executor": {
                        "harness": "claude-sdk",
                        "model": reviewer_model,
                    },
                    "prompt": "You are a code reviewer.",
                },
            },
        },
    )

    # Configure parent LLM responses: issue sys_session_send, then
    # summarise after collecting the result.
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call_{uuid.uuid4().hex[:8]}",
                        "name": "sys_session_send",
                        "arguments": json.dumps(
                            {
                                "agent": "reviewer",
                                "message": "Review /tmp/review_target.py for bugs.",
                            }
                        ),
                    }
                ]
            },
            {
                "text": (
                    "I spawned the reviewer sub-agent to review the file. "
                    "The reviewer found a division-by-zero risk in the "
                    "divide function and a range(len) antipattern in "
                    "process. Here is the detailed review output from "
                    "the sub-agent."
                ),
            },
        ],
        key=parent_model,
    )

    # Configure reviewer LLM responses.
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "text": (
                    "## Code Review: /tmp/review_target.py\n\n"
                    "### Critical Issues\n"
                    "- divide(a, b): No zero-division guard.\n\n"
                    "### Improvements\n"
                    "- process(items): Use `for item in items` "
                    "instead of range(len(items)).\n\n"
                    "### Summary\n"
                    "Two issues found: missing error handling and "
                    "an anti-pattern."
                ),
            },
        ],
        key=reviewer_model,
    )

    session_id = create_runner_bound_session(
        http_client, agent_name=agent_name, runner_id=live_runner_id
    )
    response_id = send_user_message_to_session(
        http_client,
        session_id=session_id,
        content=(
            "You have a sub-agent called 'reviewer'. Use the "
            "sys_session_send tool to spawn it and ask it to "
            "review /tmp/review_target.py."
        ),
    )

    body = poll_session_until_terminal(
        http_client,
        session_id=session_id,
        response_id=response_id,
        timeout=180,
    )
    assert body["status"] == "completed", f"Sub-agent task failed: {body.get('error')}"

    text = _extract_all_text(body)
    assert len(text) > 20, f"Expected substantial output, got: {text!r}"


# Older servers don't stop the sub-agents, and older runners let their results wake the parent.
@pytest.mark.min_server_version("0.28.0")
@pytest.mark.min_runner_version("0.28.0")
def test_interrupting_parent_stops_its_running_sub_agents(
    http_client: httpx.Client,
    live_runner_id: str,
    mock_llm_server_url: str,
) -> None:
    """Interrupting a parent stops its running researchers, which then cannot wake it."""
    reset_mock_llm(mock_llm_server_url)
    parent_model = f"mock-parent-{uuid.uuid4().hex[:6]}"
    researcher_model = f"mock-researcher-{uuid.uuid4().hex[:6]}"
    agent_name = register_inline_agent(
        http_client,
        name=f"coder-interrupt-{uuid.uuid4().hex[:6]}",
        harness="claude-sdk",
        model=parent_model,
        profile="",
        prompt="You are an orchestrator. Dispatch the researcher when asked.",
        mock_llm_base_url=mock_llm_server_url,
        extra_config={
            "tools": {
                "researcher": {
                    "type": "agent",
                    "description": "Scans the repository.",
                    "executor": {
                        "harness": "claude-sdk",
                        "model": researcher_model,
                        "auth": {
                            "type": "api_key",
                            "api_key": "mock-key",
                            "base_url": mock_llm_server_url,
                        },
                    },
                    "prompt": "You are the researcher.",
                },
            },
        },
    )
    labels = ("a", "b")
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call_{uuid.uuid4().hex[:8]}",
                        "name": "mcp__omnigent__sys_session_send",
                        "arguments": json.dumps(
                            {
                                "agent": "researcher",
                                "title": f"scan-{label}",
                                "args": f"Scan part {label} of the repository.",
                            }
                        ),
                    }
                    for label in labels
                ]
            },
            {"text": "I started both researcher scans."},
            *[{"text": "The researcher finished, so I am picking the work back up."}] * 4,
        ],
        key=parent_model,
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": f"Scan {label} complete.", "block": True} for label in labels],
        key=researcher_model,
        required_tools=["mcp__omnigent__sys_session_get_info"],
    )

    session_id = create_runner_bound_session(
        http_client, agent_name=agent_name, runner_id=live_runner_id
    )
    send_user_message_to_session(
        http_client, session_id=session_id, content="Scan the repository with the researcher."
    )

    def status(conversation_id: str) -> str | None:
        response = http_client.get(f"/v1/sessions/{conversation_id}")
        response.raise_for_status()
        return response.json().get("status")

    def researcher_ids() -> list[str]:
        response = http_client.get(
            "/v1/sessions", params={"visibility": "all", "kind": "sub_agent", "limit": 1000}
        )
        response.raise_for_status()
        return [
            row["id"]
            for row in response.json()["data"]
            if row.get("parent_session_id") == session_id
        ]

    poll_until(
        lambda: (
            len(researcher_ids()) == len(labels)
            and all(status(child) in _ACTIVE_STATUSES for child in researcher_ids())
        ),
        timeout_s=120,
    )
    children = researcher_ids()
    poll_until(
        lambda: len(get_mock_requests(mock_llm_server_url, key=parent_model)) >= 2,
        timeout_s=60,
    )
    parent_requests = len(get_mock_requests(mock_llm_server_url, key=parent_model))

    interrupt = http_client.post(
        f"/v1/sessions/{session_id}/events", json={"type": "interrupt", "data": {}}
    )
    assert interrupt.status_code == 202, interrupt.text
    deadline = time.monotonic() + 15
    still_active = children
    while still_active and time.monotonic() < deadline:
        time.sleep(0.5)
        still_active = [child for child in children if status(child) in _ACTIVE_STATUSES]
    child_statuses = {child: status(child) for child in children}

    # A researcher still running after the interrupt finishes here and reports to the parent.
    for _ in labels:
        release_mock_gate(mock_llm_server_url)
    poll_until(
        lambda: not any(status(child) in _ACTIVE_STATUSES for child in children),
        timeout_s=60,
    )
    time.sleep(10)
    wake_requests = len(get_mock_requests(mock_llm_server_url, key=parent_model)) - parent_requests
    poll_until(lambda: status(session_id) == "idle", timeout_s=60)

    assert not still_active and wake_requests == 0, (
        f"15 s after the parent was interrupted its researchers were {child_statuses}; "
        f"once they finished they woke the parent into {wake_requests} new model calls"
    )
