"""Real Codex app-server side-chat lifecycle with scripted local model replies."""

from __future__ import annotations

import json
import shutil
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from tests._helpers.browser import user_page
from tests._helpers.polling import poll_until
from tests.e2e.conftest import get_mock_requests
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

from .test_side_chat_entrypoints import _ASSISTANT, _items, _send_parent, _start_side_chat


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
    settings = pane.get_by_role("button", name="Side chat model and effort")
    expect(settings).to_be_visible(timeout=30_000)
    settings.click()
    page.get_by_test_id("side-chat-model-edit").click()
    page.get_by_placeholder("Search models…").fill("gpt-6-sol")
    option = page.locator('[data-model-id$="gpt-6-sol"]')
    selected_model = option.get_attribute("data-model-id")
    assert selected_model and selected_model != first_requests[0]["model"]
    with page.expect_response(f"**/v1/sessions/{child_id}") as picked_model:
        option.click()
    assert picked_model.value.ok
    with page.expect_response(f"**/v1/sessions/{child_id}") as picked_effort:
        page.locator('[data-effort-level="max"]').click()
    assert picked_effort.value.ok
    page.keyboard.press("Escape")
    expect(settings).to_contain_text("Max")
    expected_followup_effort = "max"
    if mobile:
        # A cleared pick must reset the thread's effort rather than inherit the previous turn.
        reset = httpx.patch(
            f"{base_url}/v1/sessions/{child_id}",
            json={"reasoning_effort": "default"},
            timeout=10.0,
        )
        reset.raise_for_status()
        assert reset.json()["reasoning_effort"] is None
        expected_followup_effort = next(
            model["defaultReasoningEffort"]
            for model in parent["model_options"]
            if model["id"] == selected_model
        )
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


@pytest.mark.timeout(300)
@pytest.mark.skipif(
    not shutil.which("codex") or not shutil.which("tmux"), reason="codex and tmux are required"
)
@pytest.mark.parametrize("entrypoint", ["slash-menu", "add-menu"])
def test_native_codex_bare_side_command_opens_side_chat_mid_turn(
    request: pytest.FixtureRequest,
    native_codex_mock_session: tuple[str, str],
    mock_llm_server_url: str,
    entrypoint: str,
) -> None:
    """``/side`` sent from the slash or ``+`` menu while Codex works opens a side chat."""
    base_url, session_id = native_codex_mock_session
    # Five characters, like "/side", so the mock routes a resent turn to the newest token.
    token = f"p{session_id[:4]}"
    parent_question = f"{token} run the long build and report back"
    parent_reply = "The long build finished."
    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": parent_reply, "block": True}],
        key=token,
        match=token,
        required_tools=[],
    )
    set_fallback_mock_llm(mock_llm_server_url, token, parent_reply)
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "Replied to a forwarded /side."}],
        key="/side",
        match="/side",
        required_tools=[],
    )
    set_fallback_mock_llm(mock_llm_server_url, "gpt-4o", "")

    page: Page = request.getfixturevalue("page")
    try:
        page.goto(f"{base_url}/c/{session_id}")
        _open_terminal_view(page)
        _wait_terminal_connected(page)
        _ensure_chat_view(page)
        composer = page.get_by_label("Message the agent")
        composer.fill(parent_question)
        page.get_by_role("button", name="Send", exact=True).click()
        expect(page.get_by_test_id("working-indicator").first).to_be_visible(timeout=60_000)
        # Release only frees a held request, so wait until the parent turn is held.
        poll_until(
            lambda: httpx.get(f"{mock_llm_server_url}/gate/pending", timeout=5.0).json()[
                "pending"
            ],
            timeout_s=60.0,
            interval_s=0.25,
        )

        if entrypoint == "slash-menu":
            composer.fill("/side")
            page.get_by_test_id("slash-menu-item-side").click()
        else:
            page.get_by_test_id("composer-attach").click()
            page.get_by_role("menuitem", name="Start a new side chat").click()
        # The menu may open the side chat itself or prefill "/side " to send.
        page.wait_for_function(
            """() => document.querySelector('[data-testid="side-chat-input"]') ||
                document.querySelector('[aria-label="Message the agent"]')?.value === "/side " """
        )
        side_input = page.get_by_test_id("side-chat-input")
        if side_input.count() == 0:
            composer.press("Enter")

        side_bubble = page.locator('[data-testid="message-bubble"][data-role="user"]').filter(
            has_text="/side"
        )
        expect(side_input.or_(side_bubble).first).to_be_visible(timeout=30_000)
        expect(side_bubble).to_have_count(0)
        expect(side_input).to_be_visible()
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0)

    expect(page.locator(_ASSISTANT).filter(has_text=parent_reply)).to_be_visible(timeout=60_000)
    expect(page.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    user_items = [item for item in _items(base_url, session_id) if item.get("role") == "user"]
    assert "/side" not in str(user_items)
    forwarded = [
        block["text"]
        for request_body in get_mock_requests(mock_llm_server_url)
        for item in request_body.get("input", [])
        if item.get("role") == "user"
        for block in item.get("content") or []
        if isinstance(block, dict) and str(block.get("text", "")).strip().startswith("/side")
    ]
    assert forwarded == []
