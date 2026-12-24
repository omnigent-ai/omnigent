"""A side chat can branch from an earlier response, and the parent links back to it.

The fixture's openai-agents runner answers through the mock LLM, so the fork,
runner binding and the model's input all run against the real backend. Label
stamping lives in the server tests and the plural link and menu in the web
component tests.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import get_mock_requests
from tests.e2e_ui.chat.test_side_chat_entrypoints import (
    _items,
    _send_parent,
    side_chat_forks,  # noqa: F401
)
from tests.e2e_ui.conftest import configure_mock_llm

_LINK = '[data-testid="side-chat-link"]'


@pytest.mark.timeout(240)
def test_side_chat_from_an_earlier_response_sees_only_history_up_to_it(
    page: Page,
    seeded_session: tuple[str, str],
    side_chat_forks: list[str],  # noqa: F811
    mock_llm_server_url: str,
) -> None:
    base_url, session_id = seeded_session
    first_q, first_a = f"anchor-one-{session_id}: first question", "Answer to the first question."
    second_q, second_a = f"anchor-two-{session_id}: second question", "Answer to the second one."
    configure_mock_llm(mock_llm_server_url, [{"text": first_a}], match=first_q)
    configure_mock_llm(mock_llm_server_url, [{"text": second_a}], match=second_q)
    page.goto(f"{base_url}/c/{session_id}")
    _send_parent(page, first_q, first_a)
    _send_parent(page, second_q, second_a)
    # A user turn has its own `turn_` id; the replies carry the `resp_` ones.
    first_id, second_id = [
        str(item["response_id"])
        for item in _items(base_url, session_id)
        if str(item["response_id"]).startswith("resp_")
    ][-2:]
    main = page.locator("main")
    first = main.locator(f'[data-message-id="{first_id}"]').first
    second = main.locator(f'[data-message-id="{second_id}"]').first

    # Branch from the first response, not the newest one.
    first.hover()
    first.get_by_test_id("side-chat-from-response").click()
    rail = page.get_by_role("complementary", name="Workspace")
    expect(rail.get_by_role("tab", name="Side chat 1", selected=True)).to_be_visible(
        timeout=30_000
    )
    expect(first.locator(_LINK)).to_have_text("1 side chat", timeout=30_000)
    expect(second.locator(_LINK)).to_have_count(0)

    # The side chat answers from that point of the conversation, not from the newest one.
    side_q, side_a = f"anchor-side-{session_id}: what did you just say?", "You just answered it."
    configure_mock_llm(mock_llm_server_url, [{"text": side_a}], match=side_q)
    page.get_by_test_id("side-chat-input").fill(side_q)
    page.get_by_test_id("side-chat-send").click()
    expect(page.locator(".side-chat-backdrop").get_by_text(side_a, exact=True)).to_be_visible(
        timeout=30_000
    )
    model_input = next(
        json.dumps(request.get("input", []))
        for request in get_mock_requests(mock_llm_server_url, key="gpt-4o-mini")
        if side_q in json.dumps(request.get("input", []))
    )
    assert first_a in model_input
    assert second_q not in model_input and second_a not in model_input

    # After a reload the link is still there and reopens the side chat.
    page.reload()
    expect(first.locator(_LINK)).to_have_text("1 side chat", timeout=30_000)
    first.locator(_LINK).click()
    expect(rail.get_by_role("tab", name="Side chat 1", selected=True)).to_be_visible(
        timeout=30_000
    )
    expect(page.locator(".side-chat-backdrop").get_by_text(side_a, exact=True)).to_be_visible()
