"""A side chat can branch from a chosen response, and the parent links back to it.

The fixture's openai-agents runner answers through the mock LLM. Fork, runner
binding, the side-chat listing and the transcript's links all run against the
real backend.
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests.e2e.conftest import get_mock_requests
from tests.e2e_ui.chat.test_side_chat_entrypoints import _items, _send_parent
from tests.e2e_ui.conftest import configure_mock_llm, open_right_rail

_LINK = '[data-testid="side-chat-link"]'


@pytest.fixture
def browser_context_args(browser_context_args: dict[str, Any]) -> dict[str, Any]:
    """A desktop-sized page, and recording at the same size when a demo is filmed."""
    size = {"width": 1440, "height": 900}
    return {**browser_context_args, "viewport": size, "record_video_size": size}


def _hold(page: Page, ms: int = 1_500) -> None:
    """Pause so a recording shows each step; a plain run does not wait."""
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        page.wait_for_timeout(ms)


def _response_ids(base_url: str, session_id: str) -> list[str]:
    """The parent's assistant response ids, oldest first (a user turn has its own ``turn_`` id)."""
    ids: list[str] = []
    for item in _items(base_url, session_id):
        response_id = str(item["response_id"])
        if response_id.startswith("resp_") and response_id not in ids:
            ids.append(response_id)
    return ids


def _main_response(page: Page, response_id: str) -> Locator:
    """The parent transcript's bubble for *response_id*, not a side chat's copy of it."""
    return (
        page.locator("main")
        .locator(f'[data-testid="message-bubble"][data-message-id="{response_id}"]')
        .first
    )


def _side_chat_from(page: Page, response: Locator) -> None:
    response.hover()
    response.get_by_test_id("side-chat-from-response").click()


def _anchor(base_url: str, side_chat_id: str) -> str | None:
    response = httpx.get(f"{base_url}/v1/sessions/{side_chat_id}", timeout=10.0)
    response.raise_for_status()
    return response.json()["labels"].get("omnigent.side_chat.source_response_id")


@pytest.mark.timeout(240)
def test_side_chat_from_an_earlier_response_is_linked_under_it(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
    runner_id: str,
) -> None:
    base_url, session_id = seeded_session
    first_q, first_a = f"anchor-one-{session_id}: first question", "Answer to the first question."
    second_q, second_a = f"anchor-two-{session_id}: second question", "Answer to the second one."
    configure_mock_llm(mock_llm_server_url, [{"text": first_a}], match=first_q)
    configure_mock_llm(mock_llm_server_url, [{"text": second_a}], match=second_q)
    page.goto(f"{base_url}/c/{session_id}")
    _send_parent(page, first_q, first_a)
    _send_parent(page, second_q, second_a)
    first_id, second_id = _response_ids(base_url, session_id)[-2:]
    first, second = _main_response(page, first_id), _main_response(page, second_id)
    parent_items = _items(base_url, session_id)
    _hold(page)

    # Branch from the first response, not the newest one.
    _side_chat_from(page, first)
    rail = page.get_by_role("complementary", name="Workspace")
    expect(rail.get_by_role("tab", name="Side chat 1", selected=True)).to_be_visible(
        timeout=30_000
    )
    _hold(page, 2_000)

    # Its link appears under that response alone, with no reload.
    expect(first.locator(_LINK)).to_have_text("1 side chat", timeout=30_000)
    expect(second.locator(_LINK)).to_have_count(0)
    side_chats = httpx.get(f"{base_url}/v1/sessions/{session_id}/side_chats", timeout=10.0)
    side_chats.raise_for_status()
    [listed] = side_chats.json()["data"]
    assert listed["source_response_id"] == first_id
    assert _anchor(base_url, listed["id"]) == first_id
    child = httpx.get(f"{base_url}/v1/sessions/{listed['id']}", timeout=10.0)
    child.raise_for_status()
    assert child.json()["runner_id"] == runner_id
    assert _items(base_url, session_id) == parent_items
    # The copied transcript ends at the chosen response; the side chat's pane hides it.
    copied = str(_items(base_url, listed["id"]))
    assert first_q in copied and first_a in copied
    assert second_q not in copied and second_a not in copied
    _hold(page)

    # The side chat answers from that point of the conversation, not from the newest one.
    side_q, side_a = f"anchor-side-{session_id}: what did you just say?", "You just answered it."
    configure_mock_llm(mock_llm_server_url, [{"text": side_a}], match=side_q)
    page.get_by_test_id("side-chat-input").fill(side_q)
    page.get_by_test_id("side-chat-send").click()
    pane = page.locator(".side-chat-backdrop")
    expect(pane.get_by_text(side_a, exact=True)).to_be_visible(timeout=30_000)
    model_input = next(
        json.dumps(request.get("input", []))
        for request in get_mock_requests(mock_llm_server_url, key="gpt-4o-mini")
        if side_q in json.dumps(request.get("input", []))
    )
    assert first_a in model_input
    assert second_q not in model_input and second_a not in model_input
    _hold(page, 2_000)

    # After a reload the link is still there and opens the side chat.
    page.reload()
    expect(first.locator(_LINK)).to_have_text("1 side chat", timeout=30_000)
    _hold(page)
    first.locator(_LINK).click()
    expect(rail.get_by_role("tab", name="Side chat 1", selected=True)).to_be_visible(
        timeout=30_000
    )
    expect(page.locator(".side-chat-backdrop").get_by_text(side_a, exact=True)).to_be_visible()
    _hold(page, 2_000)

    # A second side chat from the same response makes it a count with a menu.
    _side_chat_from(page, first)
    expect(first.locator(_LINK)).to_have_text("2 side chats", timeout=30_000)
    expect(rail.get_by_role("tab", name="Side chat 2", selected=True)).to_be_visible()
    first.locator(_LINK).click()
    expect(page.get_by_test_id("side-chat-link-item")).to_have_count(2)
    _hold(page)
    # The menu lists the older side chat first; it is the one that answered above.
    page.get_by_test_id("side-chat-link-item").nth(0).click()
    expect(page.locator(".side-chat-backdrop").get_by_text(side_a, exact=True)).to_be_visible()
    _hold(page, 2_000)

    # A side chat from the newest response carries the whole transcript and links there.
    _side_chat_from(page, second)
    expect(second.locator(_LINK)).to_have_text("1 side chat", timeout=30_000)
    expect(first.locator(_LINK)).to_have_text("2 side chats")
    listed_all = httpx.get(f"{base_url}/v1/sessions/{session_id}/side_chats", timeout=10.0).json()
    [newest] = [row for row in listed_all["data"] if row["source_response_id"] == second_id]
    assert second_a in str(_items(base_url, newest["id"]))
    _hold(page, 2_500)


@pytest.mark.timeout(240)
def test_side_chat_command_links_under_the_newest_response(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """Existing entry points copy the whole transcript, and anchor to its last response."""
    base_url, session_id = seeded_session
    question, reply = f"anchor-last-{session_id}: question", "Only answer so far."
    configure_mock_llm(mock_llm_server_url, [{"text": reply}], match=question)
    page.goto(f"{base_url}/c/{session_id}")
    _send_parent(page, question, reply)
    [response_id] = _response_ids(base_url, session_id)[-1:]

    page.get_by_placeholder("Send a message…").fill("/side what did you just say?")
    page.get_by_role("button", name="Send", exact=True).click()

    expect(_main_response(page, response_id).locator(_LINK)).to_have_text(
        "1 side chat", timeout=30_000
    )
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    expect(rail.get_by_role("tab", name="Side chat 1", selected=True)).to_be_visible()
    [side_chat] = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/side_chats", timeout=10.0
    ).json()["data"]
    assert side_chat["source_response_id"] == response_id
    assert reply in str(_items(base_url, side_chat["id"]))
