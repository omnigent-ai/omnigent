"""Guard native side-chat fencing when the parent is paused after a tool result."""

from __future__ import annotations

import json
import shutil
import time
from typing import Any

import httpx
import pytest
from playwright.sync_api import Page, expect

from omnigent.runtime.prompt import SIDE_REFERENCE_ONLY_INSTRUCTIONS
from tests._helpers.mock_llm import find_captured_tool_result
from tests.e2e.conftest import release_mock_gate
from tests.e2e_ui.chat.test_side_chat_entrypoints import _ASSISTANT, _start_side_chat
from tests.e2e_ui.conftest import (
    configure_mock_llm,
    reset_mock_llm,
    set_fallback_mock_llm,
)
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view


def _wait_for_gate(mock_url: str, *, timeout_s: float) -> None:
    """Wait until a model request is parked on the mock gate."""
    deadline = time.monotonic() + timeout_s
    while not httpx.get(f"{mock_url}/gate/pending", timeout=5.0).json()["pending"]:
        assert time.monotonic() < deadline, "the held main turn never reached the mock gate"
        time.sleep(0.5)


def _message_text(message: dict[str, Any]) -> str:
    """Flatten a request message's content to plain text for matching."""
    return json.dumps(message.get("content"), ensure_ascii=False)


@pytest.mark.nightly
@pytest.mark.min_server_version("0.21.0")
@pytest.mark.min_runner_version("0.21.0")
@pytest.mark.timeout(300)
@pytest.mark.skipif(
    shutil.which("claude") is None or shutil.which("tmux") is None,
    reason="claude and tmux are required",
)
def test_native_claude_side_chat_opened_mid_turn_fences_the_parent_partial_context(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """The side chat's model request reads parent context, one boundary, then the question."""
    base_url, session_id = native_claude_mock_session
    nonce = session_id[:8]
    task = f"main-task-{nonce}: run the shell check and report progress"
    progress = "Main task progress: the shell check passed on every service."
    question = f"side-question-{nonce}-{nonce}: which dashboard shows weekly users?"
    side_reply = "The usage dashboard shows weekly active users."
    call_id = f"toolu_check_{nonce}"
    reset_mock_llm(mock_llm_server_url)
    set_fallback_mock_llm(mock_llm_server_url, "_policy_llm_", '{"action":"allow","reason":""}')
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": call_id,
                        "name": "Bash",
                        "arguments": json.dumps({"command": "echo scanning services"}),
                    }
                ]
            },
            {"text": progress, "block": True},
        ],
        match=task.split(":", 1)[0],
        required_tools=["Bash"],
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": side_reply}],
        match=question.split(":", 1)[0],
    )

    page: Page = request.getfixturevalue("page")
    try:
        page.goto(f"{base_url}/c/{session_id}")
        _ensure_chat_view(page)
        composer = page.get_by_placeholder("Send a message…")
        expect(composer).to_be_enabled(timeout=120_000)
        composer.fill(task)
        page.get_by_role("button", name="Send", exact=True).click()
        _wait_for_gate(mock_llm_server_url, timeout_s=120.0)

        _start_side_chat(page, "slash", question)
        pane = page.locator(".side-chat-backdrop")
        expect(pane.locator(_ASSISTANT).filter(has_text=side_reply)).to_be_visible(timeout=120_000)

        captured = httpx.get(f"{mock_llm_server_url}/mock/message_requests", timeout=10.0)
        captured.raise_for_status()
        side_requests = [
            entry["body"]
            for entry in captured.json()["requests"]
            if question in json.dumps(entry["body"].get("messages", []), ensure_ascii=False)
        ]
        assert side_requests, "the side question never reached the model"
        # The side chat's own request carries the most history; title requests are shorter.
        side_body = max(side_requests, key=lambda body: len(body["messages"]))
        # Claude can merge adjacent user records; compare their content blocks in wire order.
        message_blocks: list[dict[str, Any]] = [
            {**message, "content": [block]}
            for message in side_body["messages"]
            for block in (
                message["content"]
                if isinstance(message.get("content"), list)
                else [{"type": "text", "text": message.get("content")}]
            )
        ]

        def positions(matches: Any) -> list[int]:
            return [index for index, message in enumerate(message_blocks) if matches(message)]

        boundaries = positions(
            lambda message: (
                message.get("role") == "user"
                and SIDE_REFERENCE_ONLY_INSTRUCTIONS in _message_text(message)
            )
        )
        assert len(boundaries) == 1, f"expected one reference-only boundary, got {boundaries}"
        (task_index,) = positions(lambda message: task in _message_text(message))
        tool_output = find_captured_tool_result([side_body], call_id)
        assert tool_output is not None and "scanning services" in tool_output, tool_output
        tool_results = positions(
            lambda message: (
                message.get("role") == "user"
                and isinstance(message.get("content"), list)
                and any(
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("tool_use_id") == call_id
                    for block in message["content"]
                )
            )
        )
        assert tool_results, "the parent's tool result is missing from the side request"
        (question_index,) = positions(lambda message: question in _message_text(message))
        assert task_index < tool_results[-1] < boundaries[0] < question_index

        release_mock_gate(mock_llm_server_url)
        expect(page.locator(_ASSISTANT).filter(has_text=progress)).to_be_visible(timeout=120_000)
        expect(pane.get_by_text(progress)).to_have_count(0)
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0).raise_for_status()
