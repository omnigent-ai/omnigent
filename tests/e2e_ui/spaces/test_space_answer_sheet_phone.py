"""E2E: on a phone, the space's Answer sheet takes a tap on an option's text.

The sheet's Close button and the consent buttons are at least 44 px, and the "Ready in a
moment" line is gone once the sheet is armed. Tapping the option text picks it, and the
answer reaches the waiting hook.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.spaces.space_setup import wait_until_sessions_access_prompt_arms
from tests.e2e_ui.spaces.test_space_pending_input import (
    _FORM,
    _FORMAT_QUESTION,
    _POPOVER,
    _QUESTION_TITLE,
    _SUBMIT,
    _UI_MS,
    _answered,
    _card,
    _create_where_was_i,
    _park,
    _question,
    _seed_scan,
    _session,
    _when_armed,
)

_PHONE = pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844},
    is_mobile=True,
    has_touch=True,
)
_MIN_TOUCH_PX = 44


def _is_touch_sized(button: Locator) -> bool:
    box = button.bounding_box()
    return box is not None and box["width"] >= _MIN_TOUCH_PX and box["height"] >= _MIN_TOUCH_PX


def _expect_touch_size(button: Locator, label: str) -> None:
    """Poll: a dialog's open animation scales its box until it settles."""
    button.wait_for(state="visible", timeout=_UI_MS)
    poll_until(lambda: _is_touch_sized(button), timeout_s=10.0)
    assert _is_touch_sized(button), label


@_PHONE
@pytest.mark.timeout(300)
def test_phone_answer_sheet_takes_a_tap_on_an_option(page: Page, spaces_server: str) -> None:
    base = spaces_server
    question_id = _session(base)
    other_id = _session(base)
    space_id = _create_where_was_i(page, base)
    _seed_scan(base, space_id, question_id, other_id)
    page.goto(f"{base}/space/{space_id}")
    frame = page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]")
    expect(frame.get_by_text(_QUESTION_TITLE).first).to_be_visible(timeout=_UI_MS)

    # The live-status consent dialog's buttons are touch-sized on a phone.
    frame.get_by_role("button", name="Show live status").click()
    _expect_touch_size(page.get_by_role("button", name="Not now", exact=True), "consent Not now")
    _expect_touch_size(page.get_by_role("button", name="Allow", exact=True), "consent Allow")
    _expect_touch_size(
        page.get_by_role("button", name="Don’t allow", exact=True), "consent decline"
    )
    wait_until_sessions_access_prompt_arms(page)
    page.get_by_role("button", name="Allow", exact=True).click()
    expect(frame.get_by_role("button", name="Live status on")).to_be_visible(timeout=_UI_MS)

    question, question_sink = _park(base, question_id, _question(_FORMAT_QUESTION, "call_sheet"))
    answer = _card(frame, _QUESTION_TITLE).get_by_role("button", name="Answer")
    expect(answer).to_be_visible(timeout=_UI_MS)
    answer.click()

    popover = page.locator(_POPOVER)
    form = popover.locator(_FORM)
    expect(form.get_by_text(_FORMAT_QUESTION)).to_be_visible(timeout=_UI_MS)
    _expect_touch_size(popover.get_by_role("button", name="Close", exact=True), "sheet Close")

    # Once the sheet arms, its wait line is gone, and a tap on the option's text picks it.
    _when_armed(popover)
    expect(popover.get_by_text("Ready in a moment")).to_be_hidden()
    form.get_by_text("Parquet", exact=True).tap()
    expect(form.get_by_role("radio", name="Parquet")).to_be_checked()
    # Choosing an option is a change, so the sheet waits for its quiet interval before Submit.
    _when_armed(popover)
    form.locator(_SUBMIT).click()
    verdict = _answered(question, question_sink)["hookSpecificOutput"]["decision"]
    assert verdict["updatedInput"]["answers"] == {_FORMAT_QUESTION: "Parquet"}, verdict
