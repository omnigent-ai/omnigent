"""E2E: keyboard focus across the space preview, the Answer popover and the Share dialog.

A template preview runs its page in a sandboxed frame. Tab must not stop inside that frame,
so the dialog's own controls stay reachable and Escape closes it. Closing the Answer popover
that a space opens beside its frame returns focus to the space's frame, since the space
re-renders its controls and the Answer control itself can't be targeted from the host. Closing
the session's Share dialog returns focus to the Share button.

Runs on the spaces server with no LLM. The Answer case parks a permission prompt through the
permission hook, as the pending-input tests do.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from playwright.sync_api import Browser, Page, expect

from tests.e2e_ui.collaboration._multi_user_server import (
    ADMIN_EMAIL,
    spawn_multi_user_server,
)
from tests.e2e_ui.spaces.space_setup import wait_until_sessions_access_prompt_arms
from tests.e2e_ui.spaces.test_space_pending_input import (
    _FORMAT_QUESTION,
    _POPOVER,
    _QUESTION_TITLE,
    _card,
    _create_where_was_i,
    _park,
    _question,
    _seed_scan,
    _session,
    _when_armed,
)

_UI_MS = 20_000


@pytest.mark.timeout(200)
def test_template_preview_escape_closes_and_tab_skips_its_frame(
    page: Page, spaces_server: str
) -> None:
    page.goto(f"{spaces_server}/space")
    page.get_by_test_id("new-space-button").click()
    page.get_by_role("button", name="Where was I?").click()
    preview = page.get_by_role("dialog", name="Where was I?")
    expect(preview).to_be_visible(timeout=_UI_MS)
    expect(preview.locator("iframe[sandbox]")).to_be_attached(timeout=_UI_MS)

    # Tab moves through the dialog's controls only; the preview frame is not a stop.
    stops = []
    for _ in range(6):
        page.keyboard.press("Tab")
        stops.append(page.evaluate("() => document.activeElement.tagName"))
    assert "IFRAME" not in stops, stops

    # Escape closes the preview from wherever focus is in the dialog.
    page.keyboard.press("Escape")
    expect(preview).to_be_hidden(timeout=_UI_MS)


@pytest.mark.timeout(400)
def test_answer_popover_escape_returns_focus_to_the_space(page: Page, spaces_server: str) -> None:
    base = spaces_server
    question_id = _session(base)
    permission_id = _session(base)
    space_id = _create_where_was_i(page, base)
    _seed_scan(base, space_id, question_id, permission_id)
    page.goto(f"{base}/space/{space_id}")
    # The space document sits inside the host document that carries its frame policy.
    frame = page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")
    expect(frame.get_by_text(_QUESTION_TITLE).first).to_be_visible(timeout=_UI_MS)
    frame.get_by_role("button", name="Show live status").click()
    wait_until_sessions_access_prompt_arms(page)
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.get_by_role("button", name="Live status on")).to_be_visible(timeout=_UI_MS)

    _question_thread, _question_sink = _park(
        base, question_id, _question(_FORMAT_QUESTION, "call_focus_q1")
    )
    answer = _card(frame, _QUESTION_TITLE).get_by_role("button", name="Answer")
    expect(answer).to_be_visible(timeout=_UI_MS)
    answer.click()
    popover = page.locator(_POPOVER)
    expect(popover.get_by_text(_FORMAT_QUESTION)).to_be_visible(timeout=_UI_MS)
    _when_armed(popover)

    page.keyboard.press("Escape")
    expect(popover).to_be_hidden(timeout=_UI_MS)
    # The space re-renders its cards, so the Answer control itself can't be targeted from the
    # host; focus returns to the space's frame instead of the page body.
    expect(page.locator("iframe[sandbox]")).to_be_focused(timeout=_UI_MS)


@pytest.fixture(scope="module")
def multi_user_share_server(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator:
    """A non-single-user server, so the session's Share button is offered."""
    server_tmp = tmp_path_factory.mktemp("space_keyboard_focus_share")
    yield from spawn_multi_user_server(mock_llm_server_url, server_tmp)


def test_share_dialog_escape_returns_focus_to_share_button(
    browser: Browser, multi_user_share_server
) -> None:
    context = browser.new_context(extra_http_headers={"X-Forwarded-Email": ADMIN_EMAIL})
    try:
        page = context.new_page()
        page.goto(f"{multi_user_share_server.public_url}/c/{multi_user_share_server.session_id}")
        share = page.get_by_role("button", name="Share session")
        expect(share).to_be_enabled(timeout=60_000)
        share.click()
        dialog = page.get_by_role("dialog").filter(has_text="Share this session")
        expect(dialog).to_be_visible(timeout=_UI_MS)
        # Move focus into the dialog first, as a keyboard user would.
        page.keyboard.press("Tab")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden(timeout=_UI_MS)
        expect(share).to_be_focused(timeout=_UI_MS)
    finally:
        context.close()
