"""E2E: Edit and resend in a Claude Code native session rewinds to the message."""

from __future__ import annotations

import json
import re
import uuid

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import get_mock_requests
from tests.e2e_ui.conftest import configure_mock_llm
from tests.e2e_ui.messages.test_message_render_parity import _ensure_chat_view
from tests.e2e_ui.messages.test_native_claude_render_parity import (
    _open_terminal_view,
    _wait_terminal_connected,
)

_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_USER = '[data-testid="message-bubble"][data-role="user"]'
_COMPOSER_LABEL = "Message the agent"
_TURN_TIMEOUT_MS = 180_000


def _send_and_wait(page: Page, text: str, reply: str) -> None:
    composer = page.get_by_label(_COMPOSER_LABEL)
    composer.fill(text)
    composer.press("Enter")
    expect(page.locator(_ASSISTANT, has_text=reply).first).to_be_visible(timeout=_TURN_TIMEOUT_MS)
    expect(page.get_by_test_id("working-indicator")).to_have_count(0, timeout=_TURN_TIMEOUT_MS)


@pytest.mark.timeout(600)
def test_claude_native_edit_and_resend_rewinds_to_the_message(
    request: pytest.FixtureRequest,
    native_claude_mock_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """Edit and resend on the second prompt rewinds there, then sends it edited."""
    base_url, source_id = native_claude_mock_session
    uid = uuid.uuid4().hex[:6]
    # Later requests repeat earlier prompts, so each newer token is longer.
    first, second = f"t1-{uid}", f"turn2-{uid}"
    edited = f"resent-{uid}"
    for token, reply in ((first, "ack one"), (second, "ack two"), (edited, "ack edited")):
        configure_mock_llm(mock_llm_server_url, [{"text": reply}] * 20, key=token, match=token)

    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/c/{source_id}")
    _open_terminal_view(page)
    _wait_terminal_connected(page)
    _ensure_chat_view(page)
    _send_and_wait(page, f"Say ack. {first}", "ack one")
    _send_and_wait(page, f"Say ack. {second}", "ack two")

    bubble = page.locator(_USER).filter(has_text=second)
    bubble.hover()
    bubble.get_by_role("button", name="Edit and resend", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit and resend this message?")
    expect(dialog).to_contain_text("Workspace files aren't rolled back.")
    dialog.get_by_role("button", name="Rewind and edit").click()

    expect(page).not_to_have_url(re.compile(f"/c/{source_id}$"), timeout=60_000)
    rewound_id = page.url.rsplit("/c/", 1)[1]
    request.addfinalizer(
        lambda: httpx.delete(f"{base_url}/v1/sessions/{rewound_id}", timeout=10.0)
    )
    _ensure_chat_view(page)
    composer = page.get_by_label(_COMPOSER_LABEL)
    expect(composer).to_have_value(f"Say ack. {second}", timeout=30_000)
    expect(page.locator(_USER).filter(has_text=first)).to_be_visible()
    expect(page.locator(_USER).filter(has_text=second)).to_have_count(0)

    _send_and_wait(page, f"Say ack. {edited}", "ack edited")
    expect(page.locator(_USER)).to_have_count(2)
    edited_requests = [
        body for body in map(json.dumps, get_mock_requests(mock_llm_server_url)) if edited in body
    ]
    assert edited_requests
    assert any(first in body for body in edited_requests)
    for dropped in (second, "ack two"):
        assert not any(dropped in body for body in edited_requests), dropped
