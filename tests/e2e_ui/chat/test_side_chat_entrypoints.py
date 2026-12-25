"""Generic side-chat entry points and real fork/send journeys.

The fixture's openai-agents runner answers through the mock LLM. Host-launch
tests replace only host provisioning, while fork, runner binding, message
dispatch, streaming, and transcript persistence use the real backend.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect

from tests._helpers.browser import user_page
from tests.e2e.conftest import get_mock_requests
from tests.e2e_ui.conftest import configure_mock_llm, fetch_with_retry, open_right_rail

_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'


@pytest.fixture
def side_chat_forks(page: Page, seeded_session: tuple[str, str]) -> Iterator[list[str]]:
    """Track real forks and remove them from the fixture-owned server afterward."""
    base_url, session_id = seeded_session
    child_ids: list[str] = []
    pattern = f"**/v1/sessions/{session_id}/fork"

    # The shared server leaves the flag off so the visual baselines stay unchanged.
    def advertise_anchors(route: Route) -> None:
        response = route.fetch()
        body = response.json()
        body.setdefault("features", {})["side_chat_anchors"] = True
        route.fulfill(response=response, json=body)

    page.route("**/v1/info", advertise_anchors)

    def track_fork(route: Route) -> None:
        assert route.request.post_data_json["side_chat"] is True
        response = route.fetch()
        if response.ok:
            child_ids.append(response.json()["id"])
        route.fulfill(response=response)

    page.route(pattern, track_fork)
    try:
        yield child_ids
    finally:
        # A recording run closes the page when the test body ends.
        if not page.is_closed():
            page.unroute(pattern, track_fork)
            page.unroute("**/v1/info", advertise_anchors)
        for child_id in child_ids:
            httpx.delete(f"{base_url}/v1/sessions/{child_id}", timeout=10.0).raise_for_status()


def _items(base_url: str, session_id: str) -> list[dict[str, object]]:
    """Read the persisted transcript independently of the browser's local state."""
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/items",
        params={"limit": 100, "order": "asc"},
        timeout=10.0,
    )
    response.raise_for_status()
    return response.json()["data"]


def _send_parent(page: Page, question: str, reply: str) -> None:
    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible()
    composer.fill(question)
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(_ASSISTANT).filter(has_text=reply)).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)


def _paste_image(target: Locator, filename: str) -> None:
    target.evaluate(
        """async (target, filename) => {
            const canvas = document.createElement("canvas");
            canvas.width = 80;
            canvas.height = 60;
            canvas.getContext("2d").fillRect(0, 0, 80, 60);
            const png = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
            const transfer = new DataTransfer();
            transfer.items.add(new File([png], filename, { type: "image/png" }));
            target.dispatchEvent(new ClipboardEvent("paste", {
                clipboardData: transfer, bubbles: true, cancelable: true,
            }));
        }""",
        filename,
    )


def _wait_for_blocked_reply(page: Page, mock_url: str, who: str) -> None:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        response = httpx.get(f"{mock_url}/gate/pending", timeout=5.0)
        response.raise_for_status()
        if response.json()["pending"]:
            return
        page.wait_for_timeout(50)
    pytest.fail(f"{who} never reached the blocked LLM response")


def _start_side_chat(page: Page, entrypoint: str, question: str) -> None:
    if entrypoint == "slash":
        page.get_by_placeholder("Send a message…").fill(f"/side {question}")
        page.get_by_role("button", name="Send", exact=True).click()
    else:
        open_right_rail(page)
        rail = page.get_by_role("complementary", name="Workspace")
        rail.get_by_role("button", name="Open new", exact=True).click()
        page.get_by_role("menuitem", name="Side chat", exact=True).click()
        page.get_by_test_id("side-chat-input").fill(question)
        page.get_by_test_id("side-chat-send").click()


def test_slash_menu_lists_side_command(page: Page, seeded_session: tuple[str, str]) -> None:
    """Typing ``/side`` surfaces the ``/side`` row in the composer command menu."""
    base_url, session_id = seeded_session
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible()

    composer.fill("/side")
    # The restyled slash menu renders a row per matching command; /side is the
    # generic panel side chat, offered on every harness.
    expect(page.get_by_test_id("slash-menu-item-side")).to_be_visible()


def test_composer_add_tray_offers_a_side_chat(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    runner_id: str,
    mock_llm_server_url: str,
) -> None:
    """The ``+`` tray starts a side chat whose focused composer also opens the slash menu."""
    base_url, session_id = seeded_session
    question = f"tray-side-{session_id}: answer in the side chat"
    reply = "The add tray started a side chat."
    configure_mock_llm(mock_llm_server_url, [{"text": reply}], match=question)
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible()

    page.get_by_test_id("composer-attach").click()
    page.get_by_role("menuitem", name="Start a new side chat").click()
    side_input = page.get_by_test_id("side-chat-input")
    expect(side_input).to_be_enabled(timeout=30_000)
    expect(side_input).to_be_focused()
    side_input.fill(question)
    page.get_by_test_id("side-chat-send").click()
    expect(page.locator(".side-chat-backdrop").get_by_text(reply, exact=True)).to_be_visible(
        timeout=30_000
    )
    assert len(side_chat_forks) == 1
    response = httpx.get(f"{base_url}/v1/sessions/{side_chat_forks[0]}", timeout=10.0)
    response.raise_for_status()
    assert response.json()["runner_id"] == runner_id

    # The live side chat shares the main composer's slash menu; /help is the
    # built-in offered on every non-native harness, so it proves the menu opened.
    expect(side_input).to_be_enabled(timeout=30_000)
    side_input.fill("/")
    expect(page.get_by_test_id("slash-menu-item-help")).to_be_visible(timeout=10_000)


def test_rail_new_tab_menu_opens_a_focused_side_chat(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """The rail's "Open new" (``+``) menu lists "Side chat" and opens it ready to type."""
    base_url, session_id = seeded_session
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible()

    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("button", name="Open new", exact=True).click()
    side_chat_item = page.get_by_role("menuitem", name="Side chat", exact=True)
    expect(side_chat_item).to_be_visible()

    side_chat_item.click()
    expect(rail.get_by_role("tab", name="Side chat 1", exact=True)).to_be_visible()
    expect(page.get_by_test_id("side-chat-input")).to_be_focused()


@pytest.mark.parametrize("with_question", [False, True], ids=["bare", "with-question"])
def test_slash_side_opens_a_focused_side_chat(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
    with_question: bool,
) -> None:
    """``/side`` sent with Enter moves focus to the new side chat's composer."""
    base_url, session_id = seeded_session
    question = f"slash-focus-{session_id}: answer in the side chat"
    configure_mock_llm(mock_llm_server_url, [{"text": "Side chat answer."}], match=question)
    page.goto(f"{base_url}/c/{session_id}")
    main_composer = page.get_by_placeholder("Send a message…")
    expect(main_composer).to_be_visible()
    open_right_rail(page)

    main_composer.click()
    if with_question:
        page.keyboard.type(f"/side {question}")
    else:
        page.keyboard.type("/side")
        expect(page.get_by_test_id("slash-menu-item-side")).to_be_visible()
        page.keyboard.press("Enter")
        expect(main_composer).to_have_value("/side ")
    page.keyboard.press("Enter")

    rail = page.get_by_role("complementary", name="Workspace")
    expect(rail.get_by_role("tab", name="Side chat 1", exact=True)).to_be_visible(timeout=30_000)
    side_input = page.get_by_test_id("side-chat-input")
    expect(side_input).to_be_enabled(timeout=30_000)
    expect(side_input).to_be_focused()
    page.keyboard.type("follow up")
    expect(side_input).to_have_value("follow up")
    expect(main_composer).to_have_value("")


def test_typing_after_a_click_in_a_side_chat_goes_to_its_composer(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """A click on a side chat's reply, then typing, writes in that side chat, not the main chat."""
    base_url, session_id = seeded_session
    question = f"click-type-side-{session_id}: answer in the side chat"
    reply = "Side chat reply to click on."
    configure_mock_llm(mock_llm_server_url, [{"text": reply}], match=question)
    page.goto(f"{base_url}/c/{session_id}")
    main_composer = page.get_by_placeholder("Send a message…")
    expect(main_composer).to_be_visible()
    _start_side_chat(page, "panel", question)
    pane = page.locator("[data-side-chat-pane]")
    reply_text = pane.locator(_ASSISTANT).get_by_text(reply)
    expect(reply_text).to_be_visible(timeout=30_000)
    expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    assert len(side_chat_forks) == 1

    main_composer.click()
    reply_text.click()
    page.keyboard.type("follow up")

    expect(page.get_by_test_id("side-chat-input")).to_have_value("follow up")
    expect(page.get_by_test_id("side-chat-input")).to_be_focused()
    expect(main_composer).to_have_value("")


def test_side_chat_agent_sends_a_summary_to_the_main_chat(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """ "Send to main chat" asks the side chat's agent, which messages the main session."""
    base_url, session_id = seeded_session
    question = f"summary-side-{session_id}: answer in the side chat"
    reply = "Option B keeps the migration reversible."
    summary = f"summary-main-{session_id}: the side chat settled on option B"
    done = "Sent the summary to the main chat."
    call = {"session_id": session_id, "message": summary}
    tool_call = {"call_id": "send", "name": "sys_session_message", "arguments": json.dumps(call)}
    # The fork carries the first question, so one queue scripts all of the side chat's turns.
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": reply}, {"tool_calls": [tool_call]}, {"text": done}],
        match=question,
    )
    configure_mock_llm(
        mock_llm_server_url, [{"text": "Noted, continuing with option B."}], match=summary
    )
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible()
    _start_side_chat(page, "panel", question)
    pane = page.locator("[data-side-chat-pane]")
    expect(pane.locator(_ASSISTANT).get_by_text(reply)).to_be_visible(timeout=30_000)
    expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)

    pane.get_by_test_id("side-chat-send-to-main").click()

    # The request is an ordinary side-chat message, and the side chat's agent acts on it.
    expect(pane.get_by_text(f"(session {session_id}) with sys_session_message.")).to_be_visible()
    expect(pane.locator(_ASSISTANT).get_by_text(done)).to_be_visible(timeout=60_000)
    main_items = json.dumps(_items(base_url, session_id))
    assert summary in main_items
    assert question not in main_items


@pytest.mark.parametrize("entrypoint", ["slash", "panel"])
def test_side_chat_sends_with_stale_branch_metadata(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    runner_id: str,
    mock_llm_server_url: str,
    entrypoint: str,
) -> None:
    """A stopped parent restarts before a chat even if its saved branch is stale."""
    base_url, session_id = seeded_session
    host_id = "side-chat-test-host"
    workspace = "/workspace/existing-checkout"
    stale_branch = "worktree-from-another-machine"
    retry_posts: list[dict[str, object]] = []
    parent_stopped = True

    def source_snapshot(route: Route) -> None:
        response = fetch_with_retry(route)
        snapshot = response.json()
        snapshot.update(
            host_id=host_id,
            host_online=True,
            runner_online=not parent_stopped,
            workspace=workspace,
            git_branch=stale_branch,
        )
        route.fulfill(response=response, json=snapshot)

    def recover_parent(route: Route) -> None:
        nonlocal parent_stopped
        body = route.request.post_data_json
        if body.get("type") != "retry_session":
            route.fallback()
            return
        retry_posts.append(body)
        response = fetch_with_retry(route)
        parent_stopped = False
        route.fulfill(response=response)

    page.route(re.compile(rf"/v1/sessions/{session_id}(?:\?.*)?$"), source_snapshot)
    page.route(f"**/v1/sessions/{session_id}/events", recover_parent)
    parent_question = f"main-{session_id}: remember our main conversation"
    parent_reply = "The parent conversation is ready."
    question = f"side-{session_id}: answer this side question"
    followup = f"side-{session_id}: answer a follow-up"
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": parent_reply}],
        key=f"main-{session_id}",
        match=f"main-{session_id}",
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "First side answer."}, {"text": "Second side answer."}],
        key=f"side-{session_id}",
        match=f"side-{session_id}",
    )

    page.goto(f"{base_url}/c/{session_id}")
    _send_parent(page, parent_question, parent_reply)
    parent_items = _items(base_url, session_id)
    _start_side_chat(page, entrypoint, question)

    pane = page.locator(".side-chat-backdrop")
    expect(pane.locator(_ASSISTANT).filter(has_text="First side answer.")).to_be_visible(
        timeout=30_000
    )
    assert len(side_chat_forks) == 1
    assert retry_posts == [{"type": "retry_session", "data": {}}]
    child = httpx.get(f"{base_url}/v1/sessions/{side_chat_forks[0]}", timeout=10.0)
    child.raise_for_status()
    assert child.json()["runner_id"] == runner_id
    expect(pane.get_by_text(parent_reply, exact=True)).to_have_count(0)
    # Only "Side chat from here" anchors a side chat; these entry points copy the whole
    # history and leave no link under the parent's reply.
    listed = httpx.get(f"{base_url}/v1/sessions/{session_id}/side_chats", timeout=10.0)
    listed.raise_for_status()
    assert [row["source_response_id"] for row in listed.json()["data"]] == [None]
    expect(page.locator('main [data-testid="side-chat-link"]')).to_have_count(0)

    expect(pane.get_by_role("button", name="Side chat model and effort")).to_have_count(0)

    expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    page.get_by_test_id("side-chat-input").fill(followup)
    expect(page.get_by_test_id("side-chat-send")).to_be_enabled(timeout=30_000)
    page.get_by_test_id("side-chat-send").click()
    expect(pane.locator(_ASSISTANT).filter(has_text="Second side answer.")).to_be_visible(
        timeout=30_000
    )
    expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    assert _items(base_url, session_id) == parent_items
    child_items = _items(base_url, side_chat_forks[0])
    child_text = str(child_items)
    assert question in child_text
    assert followup in child_text
    assert "First side answer." in child_text
    assert "Second side answer." in child_text
    model_inputs = [
        json.dumps(request.get("input", []))
        for request in get_mock_requests(mock_llm_server_url, key="gpt-4o-mini")
    ]
    first_input = next(text for text in model_inputs if question in text and followup not in text)
    followup_input = next(text for text in model_inputs if followup in text)
    assert parent_question in first_input
    assert parent_reply in first_input
    assert parent_reply in followup_input
    assert question in followup_input
    assert "First side answer." in followup_input
    expect(page).to_have_url(f"{base_url}/c/{session_id}")


def test_side_chat_keeps_reader_scrolled_up_when_follow_up_reply_finishes(
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
    page: Page,
) -> None:
    """Scrolling up during a follow-up reply keeps the earlier text in view after it finishes."""
    base_url, session_id = seeded_session
    token = f"scroll-side-{session_id}"
    earlier = "\n\n".join(
        f"Earlier side-chat paragraph {n}: content the reader scrolls back to." for n in range(30)
    )
    streamed = " ".join(f"followupword{n:03d}" for n in range(60))
    configure_mock_llm(
        mock_llm_server_url,
        [
            {"text": earlier},
            {"text": streamed, "block": True, "stream": True, "chunk_delay": 0.1},
        ],
        key=token,
        match=token,
    )

    try:
        page.goto(f"{base_url}/c/{session_id}")
        expect(page.get_by_placeholder("Send a message…")).to_be_visible()
        _start_side_chat(page, "panel", f"{token}: explain in detail")
        pane = page.locator(".side-chat-backdrop")
        first_paragraph = pane.get_by_text("Earlier side-chat paragraph 0:")
        expect(pane.get_by_text("Earlier side-chat paragraph 29:")).to_be_in_viewport(
            timeout=30_000
        )
        expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
        assert len(side_chat_forks) == 1

        page.get_by_test_id("side-chat-input").fill(f"{token}: a follow-up question")
        page.get_by_test_id("side-chat-send").click()
        _wait_for_blocked_reply(page, mock_llm_server_url, "The side-chat follow-up")
        expect(pane.get_by_test_id("working-indicator")).to_be_visible()
        transcript = pane.locator(":scope > div.overflow-y-auto")
        transcript.hover()
        page.mouse.wheel(0, -transcript.evaluate("el => el.scrollHeight"))
        expect(first_paragraph).to_be_in_viewport()

        # Release the reply only once the reader has scrolled up.
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0).raise_for_status()
        expect(pane.get_by_text("followupword059", exact=False)).to_be_attached(timeout=30_000)
        expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
        # The snap lands when the turn commits, so hold briefly past completion.
        page.wait_for_timeout(1_000)
        expect(
            first_paragraph, "the side chat scrolled the reader back to the bottom"
        ).to_be_in_viewport(timeout=1_000)
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0).raise_for_status()


def test_runner_bound_side_chat_closes_without_stopping_parent(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    runner_id: str,
    mock_llm_server_url: str,
) -> None:
    """A hostless session's real runner serves the side chat and survives its closure."""
    base_url, session_id = seeded_session
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    response.raise_for_status()
    assert response.json()["host_id"] is None
    assert response.json()["runner_id"] == runner_id
    question = f"runner-side-{session_id}: answer in the side chat"
    parent_question = f"runner-parent-{session_id}: keep chatting after the side chat closes"
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "The runner answered the side chat."}],
        key=f"runner-side-{session_id}",
        match=f"runner-side-{session_id}",
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "The parent still works."}],
        key=f"runner-parent-{session_id}",
        match=f"runner-parent-{session_id}",
    )

    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible()
    _start_side_chat(page, "slash", question)
    pane = page.locator(".side-chat-backdrop")
    expect(
        pane.locator(_ASSISTANT).filter(has_text="The runner answered the side chat.")
    ).to_be_visible(timeout=30_000)
    assert len(side_chat_forks) == 1
    child_id = side_chat_forks[0]
    response = httpx.get(f"{base_url}/v1/sessions/{child_id}", timeout=10.0)
    response.raise_for_status()
    assert response.json()["runner_id"] == runner_id
    assert response.json()["host_id"] is None
    assert not any(item.get("type") == "message" for item in _items(base_url, session_id))

    with page.expect_response(f"**/v1/sessions/{child_id}/events") as stopped:
        page.get_by_role("button", name="Close Side chat 1", exact=True).click()
    assert stopped.value.ok
    expect(page.get_by_test_id("side-chat-input")).to_have_count(0)
    _send_parent(page, parent_question, "The parent still works.")
    parent_items = str(_items(base_url, session_id))
    assert parent_question in parent_items
    assert question not in parent_items


def test_ask_in_side_chat_opens_a_quoted_side_chat_tab(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """The selection's side-chat action opens a tab at once, quoting the selection there."""
    base_url, session_id = seeded_session
    parent_reply = "Retry the upload with exponential backoff."
    side_reply = "Backoff spreads the retries out so the server can recover."
    followup_reply = "The same side chat received the follow-up."
    reply_answer = "Reply quotes also stay in this side chat."
    question = f"quote-side-{session_id}: why backoff?"
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": parent_reply}],
        key=f"quote-main-{session_id}",
        match=f"quote-main-{session_id}",
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": side_reply}, {"text": followup_reply}, {"text": reply_answer}],
        key=f"quote-side-{session_id}",
        match=f"quote-side-{session_id}",
    )

    page.goto(f"{base_url}/c/{session_id}")
    _send_parent(page, f"quote-main-{session_id}: how should I retry?", parent_reply)
    page.locator(_ASSISTANT).get_by_text(parent_reply).select_text()
    page.get_by_role("button", name="Ask in side chat", exact=True).click()

    # The tab opens before any fork exists, with the quote in its own composer.
    rail = page.get_by_role("complementary", name="Workspace")
    expect(rail.get_by_role("tab", name="Side chat 1", exact=True)).to_be_visible()
    pane = page.locator(".side-chat-backdrop")
    expect(pane.get_by_test_id("composer-reply-quote")).to_contain_text(parent_reply)
    expect(page.get_by_test_id("composer-reply-quote")).to_have_count(1)
    expect(page.get_by_test_id("side-chat-input")).to_be_focused()
    assert side_chat_forks == []

    page.get_by_test_id("side-chat-input").fill(question)
    page.locator(_ASSISTANT).get_by_text(parent_reply).select_text()
    page.get_by_role("button", name="Ask in side chat", exact=True).click()
    expect(rail.get_by_role("tab", name=re.compile(r"^Side chat "))).to_have_count(1)
    expect(pane.get_by_test_id("composer-reply-quote")).to_have_count(2)
    expect(pane.get_by_role("textbox", name="Reply text before quote 2")).to_have_value(question)
    expect(page.get_by_test_id("side-chat-input")).to_have_value("")
    assert side_chat_forks == []
    page.get_by_test_id("side-chat-send").click()
    expect(pane.locator(_ASSISTANT).filter(has_text=side_reply)).to_be_visible(timeout=30_000)
    assert len(side_chat_forks) == 1
    child_text = str(_items(base_url, side_chat_forks[0]))
    assert f"> {parent_reply}" in child_text
    assert question in child_text
    assert question not in str(_items(base_url, session_id))

    page.locator(_ASSISTANT).get_by_text(parent_reply).select_text()
    page.get_by_role("button", name="Ask in side chat", exact=True).click()
    expect(rail.get_by_role("tab", name=re.compile(r"^Side chat "))).to_have_count(1)
    expect(pane.get_by_test_id("composer-reply-quote")).to_contain_text(parent_reply)
    expect(page.get_by_test_id("side-chat-input")).to_be_focused()
    assert len(side_chat_forks) == 1
    followup = question + " explain again"
    page.get_by_test_id("side-chat-input").fill(followup)
    page.get_by_test_id("side-chat-send").click()
    expect(pane.locator(_ASSISTANT).filter(has_text=followup_reply)).to_be_visible(timeout=30_000)
    assert followup in str(_items(base_url, side_chat_forks[0]))
    assert followup not in str(_items(base_url, session_id))

    pane.locator(_ASSISTANT).get_by_text(followup_reply, exact=True).select_text()
    reply_popup = page.get_by_role("button", name="Reply", exact=True)
    expect(reply_popup).to_be_visible()
    popup_bounds = reply_popup.bounding_box()
    viewport = page.viewport_size
    assert popup_bounds is not None and viewport is not None
    assert 0 <= popup_bounds["x"] <= viewport["width"] - popup_bounds["width"]
    assert 0 <= popup_bounds["y"] <= viewport["height"] - popup_bounds["height"]
    reply_popup.click()
    expect(pane.get_by_test_id("composer-reply-quote")).to_contain_text(followup_reply)
    expect(page.get_by_test_id("side-chat-input")).to_be_focused()
    expect(rail.get_by_role("tab", name=re.compile(r"^Side chat "))).to_have_count(1)
    reply_question = question + " explain this reply"
    page.get_by_test_id("side-chat-input").fill(reply_question)
    pane.locator(_ASSISTANT).get_by_text(side_reply, exact=True).select_text()
    page.get_by_role("button", name="Reply", exact=True).click()
    expect(pane.get_by_test_id("composer-reply-quote")).to_have_count(2)
    earlier_reply = pane.get_by_role("textbox", name="Reply text before quote 2")
    expect(earlier_reply).to_have_value(reply_question)
    expect(page.get_by_test_id("side-chat-input")).to_have_value("")
    edited_reply = reply_question + " in more detail"
    earlier_reply.fill(edited_reply)
    final_reply = "And explain how long to wait."
    page.get_by_test_id("side-chat-input").fill(final_reply)
    _paste_image(page.get_by_test_id("side-chat-input"), "side-chat.png")
    expect(pane.get_by_role("button", name="Remove side-chat.png", exact=True)).to_be_visible()
    expect(earlier_reply).to_have_value(edited_reply)
    expect(page.get_by_test_id("side-chat-input")).to_have_value(final_reply)
    expected_text = f"> {followup_reply}\n\n{edited_reply}\n\n> {side_reply}\n\n{final_reply}"
    parent_items = _items(base_url, session_id)
    with page.expect_request(re.compile(r"/v1/sessions/[^/]+/events$")) as sent_request:
        page.get_by_test_id("side-chat-send").click()
    request = sent_request.value
    assert request.url == f"{base_url}/v1/sessions/{side_chat_forks[0]}/events"
    content = request.post_data_json["data"]["content"]
    assert content == [
        {"type": "input_image", "file_id": content[0]["file_id"], "filename": "side-chat.png"},
        {"type": "input_text", "text": expected_text},
    ]
    expect(pane.locator(_ASSISTANT).filter(has_text=reply_answer)).to_be_visible(timeout=30_000)
    user_messages = [
        item
        for item in _items(base_url, side_chat_forks[0])
        if item.get("type") == "message" and item.get("role") == "user"
    ]
    for persisted, sent in zip(user_messages[-1]["content"], content, strict=True):
        assert sent.items() <= persisted.items()
    assert _items(base_url, session_id) == parent_items


def test_side_chat_opens_in_a_drawer_on_mobile(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """Phones show side chats in a full-screen drawer, whose ``+`` starts another ready to type."""
    base_url, session_id = seeded_session
    parent_reply = "Retry the upload with exponential backoff."
    side_reply = "Backoff spreads the retries out so the server can recover."
    side_detail = "Increase the delay after each failed attempt."
    followup_reply = "The mobile side chat received the quoted reply."
    question = f"mobile-side-{session_id}: why backoff?"
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": parent_reply}],
        key=f"mobile-main-{session_id}",
        match=f"mobile-main-{session_id}",
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": f"{side_reply}\n\n{side_detail}"}, {"text": followup_reply}],
        key=f"mobile-side-{session_id}",
        match=f"mobile-side-{session_id}",
    )

    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{base_url}/c/{session_id}")
    _send_parent(page, f"mobile-main-{session_id}: how should I retry?", parent_reply)
    page.locator(_ASSISTANT).get_by_text(parent_reply).select_text()
    page.get_by_role("button", name="Ask in side chat", exact=True).click()

    drawer = page.get_by_test_id("side-chats-panel-drawer")
    expect(drawer).to_have_attribute("data-state", "open")
    expect(drawer.get_by_test_id("composer-reply-quote")).to_contain_text(parent_reply)
    drawer.get_by_test_id("side-chat-input").fill(question)
    drawer.get_by_test_id("side-chat-send").click()
    expect(drawer.locator(_ASSISTANT).filter(has_text=side_reply)).to_be_visible(timeout=30_000)
    expect(drawer.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    assert len(side_chat_forks) == 1

    expect(drawer.get_by_role("button", name="Side chat model and effort")).to_have_count(0)

    drawer.locator(_ASSISTANT).get_by_text(side_reply, exact=True).select_text()
    reply_popup = page.get_by_role("button", name="Reply", exact=True)
    expect(reply_popup).to_be_visible()
    popup_bounds = reply_popup.bounding_box()
    viewport = page.viewport_size
    assert popup_bounds is not None and viewport is not None
    assert 0 <= popup_bounds["x"] <= viewport["width"] - popup_bounds["width"]
    assert 0 <= popup_bounds["y"] <= viewport["height"] - popup_bounds["height"]
    reply_popup.click()
    expect(drawer.get_by_test_id("composer-reply-quote")).to_contain_text(side_reply)
    expect(drawer.get_by_test_id("side-chat-input")).to_be_focused()
    first_reply = question + " explain this reply"
    drawer.get_by_test_id("side-chat-input").fill(first_reply)
    drawer.locator(_ASSISTANT).get_by_text(side_detail, exact=True).select_text()
    page.get_by_role("button", name="Reply", exact=True).click()
    expect(drawer.get_by_test_id("composer-reply-quote")).to_have_count(2)
    earlier_reply = drawer.get_by_role("textbox", name="Reply text before quote 2")
    expect(earlier_reply).to_have_value(first_reply)
    expect(drawer.get_by_test_id("side-chat-input")).to_have_value("")
    edited_reply = first_reply + " in more detail"
    earlier_reply.fill(edited_reply)
    _paste_image(earlier_reply, "mobile-side-chat.png")
    expect(
        drawer.get_by_role("button", name="Remove mobile-side-chat.png", exact=True)
    ).to_be_visible()
    expect(earlier_reply).to_have_value(edited_reply)
    final_reply = "And explain when to stop retrying."
    drawer.get_by_test_id("side-chat-input").fill(final_reply)
    expected_text = f"> {side_reply}\n\n{edited_reply}\n\n> {side_detail}\n\n{final_reply}"
    parent_items = _items(base_url, session_id)
    with page.expect_request(re.compile(r"/v1/sessions/[^/]+/events$")) as sent_request:
        drawer.get_by_test_id("side-chat-send").click()
    request = sent_request.value
    assert request.url == f"{base_url}/v1/sessions/{side_chat_forks[0]}/events"
    content = request.post_data_json["data"]["content"]
    assert content == [
        {
            "type": "input_image",
            "file_id": content[0]["file_id"],
            "filename": "mobile-side-chat.png",
        },
        {"type": "input_text", "text": expected_text},
    ]
    expect(drawer.locator(_ASSISTANT).filter(has_text=followup_reply)).to_be_visible(
        timeout=30_000
    )
    assert len(side_chat_forks) == 1
    user_messages = [
        item
        for item in _items(base_url, side_chat_forks[0])
        if item.get("type") == "message" and item.get("role") == "user"
    ]
    for persisted, sent in zip(user_messages[-1]["content"], content, strict=True):
        assert sent.items() <= persisted.items()
    assert _items(base_url, session_id) == parent_items

    # Closing the drawer keeps the side chat; the header menu brings it back.
    drawer.get_by_role("button", name="Close", exact=True).click()
    expect(drawer).to_have_attribute("data-state", "closed")
    page.get_by_role("button", name="Conversation actions").click()
    page.get_by_role("menuitem", name="Side chats").click()
    expect(drawer).to_have_attribute("data-state", "open")
    expect(drawer.locator(_ASSISTANT).filter(has_text=side_reply)).to_be_visible()

    # The drawer's + opens a fresh, empty side chat that is ready to type.
    drawer.get_by_role("button", name="New side chat", exact=True).click()
    expect(drawer.get_by_role("tab", name="Side chat 2", exact=True)).to_be_visible()
    new_input = drawer.get_by_test_id("side-chat-input")
    expect(new_input).to_be_enabled()
    expect(new_input).to_have_value("")
    expect(new_input).to_be_focused()


def test_side_chat_follows_the_user_to_another_device(
    page: Page,
    browser: Browser,
    browser_context_args: dict[str, Any],
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """A phone discovers and uses a desktop side chat; closing its tab stays local."""
    base_url, session_id = seeded_session
    parent_reply = "The parent chat answered first."
    side_reply = "Your phone can read this side-chat answer too."
    phone_reply = "Sent from the phone, answered in the side chat."
    question = f"devices-side-{session_id}: will my phone see this?"
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": parent_reply}],
        key=f"devices-main-{session_id}",
        match=f"devices-main-{session_id}",
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": side_reply}, {"text": phone_reply}],
        key=f"devices-side-{session_id}",
        match=f"devices-side-{session_id}",
    )

    page.goto(f"{base_url}/c/{session_id}")
    _send_parent(page, f"devices-main-{session_id}: start the parent", parent_reply)
    _start_side_chat(page, "panel", question)
    desktop_tab = page.get_by_role("tab", name="Side chat 1", exact=True)
    expect(page.locator(".side-chat-backdrop").locator(_ASSISTANT)).to_contain_text(
        side_reply, timeout=30_000
    )
    expect(desktop_tab).to_be_visible()
    assert len(side_chat_forks) == 1

    # A separate context has its own storage, like a second device.
    phone_options = {**browser_context_args, "viewport": {"width": 390, "height": 844}}
    with user_page(browser, headers={}, **phone_options) as phone:
        phone.goto(f"{base_url}/c/{session_id}")
        phone.get_by_role("button", name="Conversation actions").click()
        phone.get_by_role("menuitem", name="Side chats").click()
        drawer = phone.get_by_test_id("side-chats-panel-drawer")
        drawer.get_by_role("tab", name="Side chat 1", exact=True).click()
        expect(phone.get_by_role("button", name="Browse side chats")).to_have_count(0)
        expect(drawer.locator(_ASSISTANT).filter(has_text=side_reply)).to_be_visible()
        # The parent history the fork copied stays hidden here too.
        expect(drawer.locator(_ASSISTANT).filter(has_text=parent_reply)).to_have_count(0)
        expect(drawer.get_by_test_id("side-chat-input")).to_be_visible()
        # The phone can carry the side chat on, without touching the parent.
        drawer.get_by_test_id("side-chat-input").fill(f"devices-side-{session_id}: and now?")
        drawer.get_by_test_id("side-chat-send").click()
        expect(drawer.locator(_ASSISTANT).filter(has_text=phone_reply)).to_be_visible(
            timeout=30_000
        )
        parent_items = httpx.get(f"{base_url}/v1/sessions/{session_id}/items", timeout=10.0)
        assert parent_items.status_code == 200, parent_items.text
        assert phone_reply not in parent_items.text

        with phone.expect_response(f"**/v1/sessions/{side_chat_forks[0]}/events") as stopped:
            drawer.get_by_role("button", name="Close Side chat 1", exact=True).click()
        assert stopped.value.ok
        expect(drawer.get_by_role("tab", name="Side chat 1", exact=True)).to_have_count(0)
        phone.reload()
        phone.get_by_role("button", name="Conversation actions").click()
        phone.get_by_role("menuitem", name="Side chats").click()
        expect(drawer).to_be_visible()
        expect(drawer.get_by_role("button", name="Browse side chats")).to_have_count(0)
        expect(drawer.get_by_role("tab", name="Side chat 1", exact=True)).to_have_count(0)

    page.reload()
    expect(page.get_by_placeholder("Send a message…")).to_be_visible()
    expect(desktop_tab).to_be_visible()


def test_running_empty_side_chat_shows_working(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
) -> None:
    """Native status can arrive before the side chat's first conversation item."""
    base_url, session_id = seeded_session
    response = httpx.post(
        f"{base_url}/v1/sessions/{session_id}/fork",
        json={"title": "Side chat", "side_chat": True},
        timeout=10.0,
    )
    response.raise_for_status()
    child_id = response.json()["id"]
    side_chat_forks.append(child_id)
    response = httpx.post(
        f"{base_url}/v1/sessions/{child_id}/events",
        json={"type": "external_session_status", "data": {"status": "running"}},
        timeout=10.0,
    )
    response.raise_for_status()

    page.goto(f"{base_url}/c/{session_id}")
    page.evaluate(
        """({ parentId, childId }) => localStorage.setItem(
            "omnigent:session-workspace-state",
            JSON.stringify([{ id: parentId, state: {
                open: true, rightRailTab: "sidechat",
                openSideChats: [childId], selectedSideChatId: childId,
            } }]),
        )""",
        {"parentId": session_id, "childId": child_id},
    )
    page.reload()
    page.get_by_role("tab", name="Side chat 1", exact=True).click()

    pane = page.locator(".side-chat-backdrop")
    expect(pane.get_by_test_id("working-indicator")).to_be_visible()
    expect(pane.get_by_test_id("message-bubble")).to_have_count(0)
    expect(
        pane.get_by_text("Ask a question here without affecting the main conversation.")
    ).to_have_count(0)
    expect(pane.get_by_role("button", name="Interrupt side chat", exact=True)).to_be_enabled()

    response = httpx.post(
        f"{base_url}/v1/sessions/{child_id}/events",
        json={"type": "external_session_status", "data": {"status": "idle"}},
        timeout=10.0,
    )
    response.raise_for_status()
    expect(pane.get_by_test_id("working-indicator")).to_have_count(0)
    expect(pane.get_by_test_id("side-chat-interrupt")).to_have_count(0)
    expect(
        pane.get_by_text("Ask a question here without affecting the main conversation.")
    ).to_be_visible()


def test_side_chat_interrupt_allows_followup_without_stopping_parent(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """Interrupt cancels the child's real turn and keeps both conversations usable."""
    base_url, session_id = seeded_session
    question = f"interrupt-side-{session_id}: wait for me to stop this answer"
    followup = f"interrupt-side-{session_id}: answer this follow-up instead"
    parent_question = f"interrupt-parent-{session_id}: check the main conversation"
    configure_mock_llm(
        mock_llm_server_url,
        [
            {"text": "This answer should be interrupted.", "block": True},
            {"text": "The side chat continued."},
        ],
        key=f"interrupt-side-{session_id}",
        match=f"interrupt-side-{session_id}",
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "The main conversation still works."}],
        key=f"interrupt-parent-{session_id}",
        match=f"interrupt-parent-{session_id}",
    )

    try:
        page.goto(f"{base_url}/c/{session_id}")
        expect(page.get_by_placeholder("Send a message…")).to_be_visible()
        _start_side_chat(page, "slash", question)
        pane = page.locator(".side-chat-backdrop")
        expect(pane.get_by_test_id("working-indicator")).to_be_visible(timeout=30_000)
        interrupt = pane.get_by_role("button", name="Interrupt side chat", exact=True)
        expect(interrupt).to_be_enabled()
        assert len(side_chat_forks) == 1
        child_id = side_chat_forks[0]

        _wait_for_blocked_reply(page, mock_llm_server_url, "The side chat")

        parent_items = _items(base_url, session_id)
        side_input = page.get_by_test_id("side-chat-input")
        side_input.fill(followup)
        # A draft swaps Interrupt for Send, so Escape interrupts as in the main composer.
        expect(interrupt).to_have_count(0)
        with page.expect_response(f"**/v1/sessions/{child_id}/events") as interrupted:
            side_input.press("Escape")
        assert interrupted.value.ok
        assert interrupted.value.request.post_data_json["type"] == "interrupt"
        expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
        expect(interrupt).to_have_count(0)
        expect(page.get_by_test_id("side-chat-input")).to_have_value(followup)
        assert _items(base_url, session_id) == parent_items

        expect(page.get_by_test_id("side-chat-send")).to_be_enabled()
        page.get_by_test_id("side-chat-send").click()
        expect(pane.locator(_ASSISTANT).filter(has_text="The side chat continued.")).to_be_visible(
            timeout=30_000
        )
        expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
        expect(pane.get_by_text("This answer should be interrupted.", exact=True)).to_have_count(0)
        assert _items(base_url, session_id) == parent_items

        _send_parent(page, parent_question, "The main conversation still works.")
        assert followup in str(_items(base_url, child_id))
        assert question not in str(_items(base_url, session_id))
        expect(page).to_have_url(f"{base_url}/c/{session_id}")
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0).raise_for_status()


def test_side_chat_opened_while_parent_runs_answers_only_its_question(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """A side chat forked mid-turn must not run the parent's unanswered message itself."""
    base_url, session_id = seeded_session
    parent_question = f"main-task-{session_id}: keep working on the main task"
    question = f"side-task-{session_id}: answer this side question"
    parent_reply = "The main task is done."
    repeated_parent_reply = "Answering the main task again."
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": parent_reply, "block": True}, {"text": repeated_parent_reply}],
        key=f"main-task-{session_id}",
        match=f"main-task-{session_id}",
    )
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "The side answer."}],
        key=f"side-task-{session_id}",
        match=f"side-task-{session_id}",
    )

    try:
        page.goto(f"{base_url}/c/{session_id}")
        page.get_by_placeholder("Send a message…").fill(parent_question)
        page.get_by_role("button", name="Send", exact=True).click()
        _wait_for_blocked_reply(page, mock_llm_server_url, "The parent")
        _start_side_chat(page, "panel", question)

        pane = page.locator(".side-chat-backdrop")
        expect(pane.locator(_ASSISTANT).filter(has_text="The side answer.")).to_be_visible(
            timeout=30_000
        )
        expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
        assert len(side_chat_forks) == 1
        assert repeated_parent_reply not in str(_items(base_url, side_chat_forks[0]))
        expect(pane.get_by_text(repeated_parent_reply, exact=True)).to_have_count(0)

        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0).raise_for_status()
        expect(page.locator(_ASSISTANT).filter(has_text=parent_reply)).to_be_visible(
            timeout=30_000
        )
        model_inputs = [
            json.dumps(request.get("input", []))
            for request in get_mock_requests(mock_llm_server_url, key="gpt-4o-mini")
        ]
        assert sum(parent_question in text and question not in text for text in model_inputs) == 1
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0).raise_for_status()


def test_fork_from_side_chat_uses_child_and_creates_visible_session(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],
    mock_llm_server_url: str,
) -> None:
    """Fork a side-chat reply from the child and surface the promoted session."""
    base_url, parent_id = seeded_session
    question = f"fork-side-{parent_id}: answer in the side chat"
    reply = "This reply belongs only to the side chat."
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": reply}],
        key=f"fork-side-{parent_id}",
        match=f"fork-side-{parent_id}",
    )

    page.goto(f"{base_url}/c/{parent_id}")
    with page.expect_response(f"**/v1/sessions/{parent_id}/fork") as side_chat_response:
        _start_side_chat(page, "panel", question)
    assert side_chat_response.value.ok
    child_id = str(side_chat_response.value.json()["id"])
    assert side_chat_forks == [child_id]

    # The reply must come through the child's own turn: the pane treats what it
    # sees on its first load as inherited history, so a turn seeded behind its
    # back and surfaced by a reload can be hidden along with it.
    pane = page.locator(".side-chat-backdrop")
    assistant = pane.locator(_ASSISTANT).filter(has_text=reply)
    expect(assistant).to_be_visible(timeout=30_000)
    expect(pane.get_by_test_id("working-indicator")).to_have_count(0, timeout=30_000)
    reply_items = [
        item
        for item in _items(base_url, child_id)
        if item.get("type") == "message" and reply in str(item)
    ]
    assert len(reply_items) == 1, reply_items
    response_id = str(reply_items[0]["response_id"])

    assistant.hover()
    assistant.get_by_test_id("fork-from-response").click()
    dialog = page.get_by_test_id("fork-session-dialog")
    expect(dialog).to_be_visible()

    fork_id: str | None = None
    try:
        fork_pattern = re.compile(r"/v1/sessions/[^/]+/fork$")
        # Check the target before awaiting the reply, so a fork aimed at the
        # parent fails on the URL rather than on a response timeout.
        with page.expect_request(fork_pattern) as fork_request:
            page.get_by_test_id("fork-session-submit").click()
        request = fork_request.value
        assert request.url == f"{base_url}/v1/sessions/{child_id}/fork", request.url
        assert request.post_data_json["up_to_response_id"] == response_id
        response = request.response()
        assert response is not None and response.status == 201, response

        expect(page).to_have_url(
            re.compile(rf"/c/(?!{re.escape(parent_id)}|{re.escape(child_id)})[0-9a-f]{{32}}"),
            timeout=30_000,
        )
        fork_id = page.url.rsplit("/c/", 1)[1].split("?", 1)[0]
        expect(page.locator(f'a[href="/c/{fork_id}"]')).to_be_visible(timeout=20_000)
        expect(page.locator(_ASSISTANT).filter(has_text=reply)).to_be_visible(timeout=30_000)
    finally:
        if fork_id is not None:
            httpx.delete(f"{base_url}/v1/sessions/{fork_id}", timeout=10.0).raise_for_status()
