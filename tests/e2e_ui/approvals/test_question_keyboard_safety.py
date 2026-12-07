r"""E2E: keys pressed on the page never answer a parked question.

A question parked by the permission hook stays open while focus sits on the page.
Enter, Escape and a digit pressed there must not send a verdict, and Escape inside the
question's custom answer must keep the typed text. Only a click on Submit answers it.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.approvals.test_ask_user_question import (
    _APPROVAL_CARD,
    _FORM,
    _OPTION_TWO,
    _SUBMIT,
    _pending_elicitations,
    _post_ask_user_question,
)

_CUSTOM_INPUT = '[data-testid="ask-user-question-custom-input"]'
_CARD_TIMEOUT_MS = 15_000


@pytest.mark.timeout(90)
def test_keys_on_the_page_and_in_the_custom_answer_do_not_answer_the_question(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """Page-level Enter, Escape and digits leave the question pending; Escape keeps the text."""
    base_url, session_id = seeded_session
    holder: dict = {}
    hook_thread = _post_ask_user_question(base_url, session_id, holder)
    # Let the server park the elicitation before the SPA renders it.
    page.wait_for_timeout(500)

    page.goto(f"{base_url}/c/{session_id}")
    card = (
        page.locator(f'{_APPROVAL_CARD}[data-state="pending"]')
        .filter(has=page.locator(_FORM))
        .first
    )
    expect(card).to_be_visible(timeout=_CARD_TIMEOUT_MS)
    form = card.locator(_FORM)
    # Move focus off anything the page focused on load, so the keys land on the page body.
    page.evaluate("() => document.activeElement && document.activeElement.blur()")

    page.keyboard.press("Enter")
    page.keyboard.press("Escape")
    page.keyboard.press("2")
    # A key that answered would reach the hook within milliseconds; the window lets it land first.
    page.wait_for_timeout(1000)  # custom-lint: disable=sleep-then-assert -- absence is checked
    assert "response" not in holder and "error" not in holder, "a page key answered the question"
    assert _pending_elicitations(base_url, session_id), "the server dropped the pending question"
    expect(form.get_by_role("radio", name=_OPTION_TWO)).not_to_be_checked()

    custom = form.locator(_CUSTOM_INPUT)
    custom.click()
    page.keyboard.type("Charlie")
    page.keyboard.press("Escape")
    page.wait_for_timeout(1000)
    assert "response" not in holder, "Escape in the custom answer declined the question"
    expect(custom).to_have_value("Charlie")

    # Submit sends the typed answer and drains the parked hook.
    form.locator(_SUBMIT).click()
    hook_thread.join(timeout=30.0)
    assert not hook_thread.is_alive(), "the hook call did not drain after Submit"
    assert "response" in holder, holder.get("error")
