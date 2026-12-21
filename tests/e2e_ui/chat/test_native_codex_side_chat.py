"""Real Codex app-server side-chat lifecycle with scripted local model replies."""

from __future__ import annotations

import json
import shutil
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from omnigent.runtime.prompt import SIDE_REFERENCE_ONLY_INSTRUCTIONS
from tests._helpers.browser import user_page
from tests.e2e.conftest import get_mock_requests, release_mock_gate
from tests.e2e_ui.conftest import (
    configure_mock_llm,
    open_right_rail,
    reset_mock_llm,
    set_fallback_mock_llm,
)
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view
from tests.e2e_ui.messages.test_native_codex_render_parity import (
    _open_terminal_view,
    _wait_terminal_connected,
)

from .test_side_chat_entrypoints import (
    _ASSISTANT,
    _items,
    _send_parent,
    _start_side_chat,
    _wait_for_blocked_reply,
)


@pytest.mark.nightly
@pytest.mark.min_server_version("0.21.0")
@pytest.mark.min_runner_version("0.21.0")
@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "mobile"])
@pytest.mark.timeout(300)
@pytest.mark.skipif(
    not shutil.which("codex") or not shutil.which("tmux"), reason="codex and tmux are required"
)
def test_native_codex_side_chat_inherits_context_and_closes_independently(
    page: Page,
    browser: Browser,
    browser_context_args: dict[str, Any],
    native_codex_mock_session: tuple[str, str],
    mock_llm_server_url: str,
    mobile: bool,
) -> None:
    """Existing native forks change model/effort on follow-ups without changing the parent."""
    base_url, session_id = native_codex_mock_session
    page.goto(f"{base_url}/c/{session_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    _ensure_chat_view(page)
    if mobile:
        page.set_viewport_size({"width": 390, "height": 844})

    parent_question = f"native-turn-1-{session_id}: remember our parent context"
    parent_reply = "The native parent context is ready."
    question = f"native-turn-2-{session_id}: answer a side question"
    followup = f"native-turn-3-{session_id}: answer a follow-up"
    resumed_question = f"native-turn-4-{session_id}: answer in the parent"
    reset_mock_llm(mock_llm_server_url)
    for prompt, reply in (
        (parent_question, parent_reply),
        (question, "First native side answer."),
        (followup, "Second native side answer."),
        (resumed_question, "The native parent still works."),
    ):
        configure_mock_llm(
            mock_llm_server_url,
            [{"text": reply}],
            key=prompt.split(":")[0],
            match=prompt.split(":")[0],
            required_tools=[],
        )
        set_fallback_mock_llm(mock_llm_server_url, prompt.split(":")[0], reply)
    set_fallback_mock_llm(mock_llm_server_url, "gpt-4o", "")

    _send_parent(page, parent_question, parent_reply)
    parent_items = _items(base_url, session_id)
    pane = page.locator(".side-chat-backdrop")
    if mobile:
        _start_side_chat(page, "slash", question)
    else:
        open_right_rail(page)
        rail = page.get_by_role("complementary", name="Workspace")
        rail.get_by_role("button", name="Open new", exact=True).click()
        page.get_by_role("menuitem", name="Side chat", exact=True).click()
        expect(pane.get_by_role("button", name="Side chat model and effort")).to_have_count(0)
        page.get_by_test_id("side-chat-input").fill(question)
        page.get_by_test_id("side-chat-send").click()
    expect(pane.locator(_ASSISTANT).filter(has_text="First native side answer.")).to_be_visible(
        timeout=60_000
    )
    expect(pane.get_by_text(parent_reply, exact=True)).to_have_count(0)

    response = httpx.get(f"{base_url}/v1/sessions/{session_id}/child_sessions", timeout=10.0)
    response.raise_for_status()
    children = [
        child
        for child in response.json()["data"]
        if child.get("labels", {}).get("omnigent.codex_native.agent_nickname") == "Side chat"
    ]
    assert len(children) == 1
    child_id = children[0]["id"]
    parent_response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    parent_response.raise_for_status()
    child_response = httpx.get(f"{base_url}/v1/sessions/{child_id}", timeout=10.0)
    child_response.raise_for_status()
    parent, child = parent_response.json(), child_response.json()
    assert child["runner_id"] == parent["runner_id"]
    assert child["side_chat_settings_supported"] is True
    first_requests = [
        request
        for request in get_mock_requests(mock_llm_server_url)
        if any(
            item.get("role") == "user"
            and item.get("content") == [{"type": "input_text", "text": question}]
            for item in request.get("input", [])
        )
    ]
    assert first_requests
    assert {request["model"] for request in first_requests} == {"gpt-4o"}
    child_thread_id = child["labels"]["omnigent.codex_native.subagent_thread_id"]
    assert child_thread_id
    assert child_thread_id != parent["external_session_id"]

    remote_question = f"native-remote-{session_id}: continue on another device"
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "Answered on the other device."}],
        key=remote_question.split(":")[0],
        match=remote_question.split(":")[0],
        required_tools=[],
    )
    set_fallback_mock_llm(
        mock_llm_server_url, remote_question.split(":")[0], "Answered on the other device."
    )
    with user_page(browser, headers={}, **browser_context_args) as remote:
        remote.goto(f"{base_url}/c/{session_id}")
        _ensure_chat_view(remote)
        open_right_rail(remote)
        remote.get_by_role("tab", name="Side chat 1", exact=True).click()
        expect(remote.get_by_role("button", name="Browse side chats")).to_have_count(0)
        remote_pane = remote.locator(".side-chat-backdrop")
        expect(remote_pane.locator(_ASSISTANT)).to_contain_text("First native side answer.")
        expect(remote_pane.get_by_text(parent_reply, exact=True)).to_have_count(0)
        remote.get_by_test_id("side-chat-input").fill(remote_question)
        remote.get_by_test_id("side-chat-send").click()
        expect(
            remote_pane.locator(_ASSISTANT).filter(has_text="Answered on the other device.")
        ).to_be_visible(timeout=60_000)
    assert _items(base_url, session_id) == parent_items

    expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    # Focus expands the compact mobile composer and reveals its settings.
    page.get_by_test_id("side-chat-input").focus()
    settings = pane.get_by_role("button", name="Side chat model and effort")
    expect(settings).to_be_visible(timeout=30_000)
    settings.click()
    page.get_by_test_id("side-chat-model-edit").click()
    option = page.locator(
        f"[data-model-id]:not([data-model-id={json.dumps(first_requests[0]['model'])}])"
    ).first
    selected_model = option.get_attribute("data-model-id")
    assert selected_model and selected_model != first_requests[0]["model"]
    with page.expect_response(f"**/v1/sessions/{child_id}") as picked_model:
        page.locator(f"[data-model-id={json.dumps(selected_model)}]").click()
    assert picked_model.value.ok
    selected_model_option = next(
        model for model in parent["model_options"] if model["id"] == selected_model
    )
    checked_effort = page.locator('[data-effort-level][data-state="checked"]')
    current_effort = (
        checked_effort.get_attribute("data-effort-level")
        if checked_effort.count()
        else selected_model_option["defaultReasoningEffort"]
    )
    selected_effort = next(
        effort["reasoningEffort"]
        for effort in reversed(selected_model_option["supportedReasoningEfforts"])
        if effort["reasoningEffort"] != current_effort
    )
    assert selected_effort
    effort_option = page.locator(f"[data-effort-level={json.dumps(selected_effort)}]")
    selected_effort_label = effort_option.inner_text()
    with page.expect_response(f"**/v1/sessions/{child_id}") as picked_effort:
        effort_option.click()
    assert picked_effort.value.ok
    page.keyboard.press("Escape")
    # Closing the menu can collapse the empty mobile composer and hide its settings.
    page.get_by_test_id("side-chat-input").focus()
    expect(settings).to_contain_text(selected_effort_label)
    expected_followup_effort = selected_effort
    if mobile:
        # A cleared pick must reset the thread's effort rather than inherit the previous turn.
        reset = httpx.patch(
            f"{base_url}/v1/sessions/{child_id}",
            json={"reasoning_effort": "default"},
            timeout=10.0,
        )
        reset.raise_for_status()
        assert reset.json()["reasoning_effort"] is None
        expected_followup_effort = selected_model_option["defaultReasoningEffort"]
    page.get_by_test_id("side-chat-input").fill(followup)
    expect(page.get_by_test_id("side-chat-send")).to_be_enabled(timeout=30_000)
    page.get_by_test_id("side-chat-send").click()
    expect(pane.locator(_ASSISTANT).filter(has_text="Second native side answer.")).to_be_visible(
        timeout=60_000
    )
    expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    assert _items(base_url, session_id) == parent_items
    child_text = str(_items(base_url, child_id))
    for text in (question, followup, "First native side answer.", "Second native side answer."):
        assert text in child_text

    side_requests = [
        request
        for request in get_mock_requests(mock_llm_server_url)
        if any(
            item.get("role") == "user"
            and item.get("content") == [{"type": "input_text", "text": followup}]
            for item in request.get("input", [])
        )
    ]
    assert side_requests
    first_input = json.dumps(first_requests[0].get("input", []))
    followup_input = json.dumps(side_requests[0].get("input", []))
    assert parent_question in first_input
    assert parent_reply in first_input
    assert question in followup_input
    assert "First native side answer." in followup_input
    assert {
        (request["model"], request.get("reasoning", {}).get("effort")) for request in side_requests
    } == {(selected_model, expected_followup_effort)}

    with page.expect_response(f"**/v1/sessions/{child_id}/events") as stopped:
        page.get_by_role("button", name="Close Side chat 1", exact=True).click()
    assert stopped.value.ok
    expect(page.get_by_test_id("side-chat-input")).to_have_count(0)
    child_response = httpx.get(f"{base_url}/v1/sessions/{child_id}", timeout=10.0)
    child_response.raise_for_status()
    assert child_response.json()["labels"]["omnigent.closed"] == "true"
    if mobile:
        page.get_by_test_id("side-chats-panel-drawer").get_by_role(
            "button", name="Close", exact=True
        ).click()
    _send_parent(page, resumed_question, "The native parent still works.")
    parent_text = str(_items(base_url, session_id))
    assert question not in parent_text
    assert followup not in parent_text
    parent_requests = [
        request
        for request in get_mock_requests(mock_llm_server_url)
        if any(
            item.get("role") == "user"
            and item.get("content") == [{"type": "input_text", "text": resumed_question}]
            for item in request.get("input", [])
        )
    ]
    assert parent_requests
    assert {request["model"] for request in parent_requests} == {"gpt-4o"}


@pytest.mark.nightly
@pytest.mark.min_server_version("0.21.0")
@pytest.mark.min_runner_version("0.21.0")
@pytest.mark.timeout(300)
@pytest.mark.skipif(
    not shutil.which("codex") or not shutil.which("tmux"), reason="codex and tmux are required"
)
def test_native_codex_side_chat_opened_mid_turn_keeps_the_running_task_as_reference(
    request: pytest.FixtureRequest,
    native_codex_mock_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """A fork of a running turn sees its task and tool output only before the side boundary."""
    base_url, session_id = native_codex_mock_session
    task = f"main-task-{session_id}: scan the services and start review sessions"
    progress = "Main task progress: the scan found 12 outstanding requests."
    question = f"side-question-{session_id}-{session_id}: which dashboard shows weekly users?"
    side_reply = "The usage dashboard shows weekly active users."
    reset_mock_llm(mock_llm_server_url)
    set_fallback_mock_llm(mock_llm_server_url, "gpt-4o", "")
    # Tool-backed queues skip the title request, which carries the same token.
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call-{session_id}",
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": "echo scanning services"}),
                    }
                ]
            },
            {"text": progress, "block": True},
        ],
        key=task.split(":")[0],
        match=task.split(":")[0],
        required_tools=["exec_command"],
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": side_reply}],
        key=question.split(":")[0],
        match=question.split(":")[0],
        required_tools=["exec_command"],
    )

    page = request.getfixturevalue("page")
    try:
        page.goto(f"{base_url}/c/{session_id}")
        _open_terminal_view(page)
        _wait_terminal_connected(page)
        _ensure_chat_view(page)
        page.get_by_placeholder("Send a message…").fill(task)
        page.get_by_role("button", name="Send", exact=True).click()
        _wait_for_blocked_reply(page, mock_llm_server_url, "The main task")
        _start_side_chat(page, "panel", question)

        pane = page.locator(".side-chat-backdrop")
        expect(pane.locator(_ASSISTANT).filter(has_text=side_reply)).to_be_visible(timeout=60_000)
        side_input = next(
            model_request["input"]
            for model_request in get_mock_requests(mock_llm_server_url)
            if any(
                item.get("content") == [{"type": "input_text", "text": question}]
                for item in model_request.get("input", [])
            )
        )

        def positions(matches: Any) -> list[int]:
            return [index for index, item in enumerate(side_input) if matches(item)]

        boundaries = positions(
            lambda item: (
                item.get("role") == "developer"
                and item.get("content")
                == [{"type": "input_text", "text": SIDE_REFERENCE_ONLY_INSTRUCTIONS}]
            )
        )
        assert len(boundaries) == 1, "The side question needs one reference-only boundary"
        tool_outputs = positions(lambda item: item.get("type") == "function_call_output")
        (task_index,) = positions(lambda item: task in json.dumps(item.get("content")))
        (question_index,) = positions(lambda item: question in json.dumps(item.get("content")))
        assert task_index < tool_outputs[-1] < boundaries[0] < question_index

        release_mock_gate(mock_llm_server_url)
        expect(page.locator(_ASSISTANT).filter(has_text=progress)).to_be_visible(timeout=60_000)
        expect(pane.get_by_text(progress)).to_have_count(0)
        children = httpx.get(f"{base_url}/v1/sessions/{session_id}/child_sessions", timeout=10.0)
        children.raise_for_status()
        (child_id,) = [child["id"] for child in children.json()["data"]]
        assert progress not in str(_items(base_url, child_id))
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0).raise_for_status()
