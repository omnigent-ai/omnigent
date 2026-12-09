"""E2E: a space the viewer leaves keeps running off screen, and shows as it was when they return.

A real browser is the only place this can be seen: moving a frame without reloading its page
is the browser's doing, and the page's draft and load count live in the frame's own document.
Runs on a dedicated server with the spaces feature on; the space's page is a static one, so no
LLM or host runs.
"""

from __future__ import annotations

import secrets

from playwright.sync_api import Page, expect

from tests.e2e_ui.spaces.space_setup import (
    STORY,
    kept_page_space,
    parked_space_frames,
    space_frame,
    story,
)

_UI_MS = 20_000
_DESKTOP = {"width": 1280, "height": 800}
_DRAFT_TEXT = "half written thought"
# Longer than the page's change check (3 s) and its watch interval, with time to spare.
_QUIET_MS = 7_000


def test_a_space_left_for_another_page_comes_back_as_it_was_and_asks_nothing_meanwhile(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = f"Kept board {secrets.token_hex(3)}"
    space_id, session_id = kept_page_space(base, name)
    page.set_viewport_size(_DESKTOP)
    polls: list[str] = []
    page.on(
        "request",
        lambda request: (
            polls.append(request.url) if request.url.endswith(f"/{space_id}/rpc") else None
        ),
    )

    def open_from_spaces_list() -> None:
        page.get_by_test_id("spaces-nav").click()
        page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
            has_text=name
        ).get_by_role("button", name=f"Open {name}").click()
        expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)

    page.goto(f"{base}/c/{session_id}")
    open_from_spaces_list()
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    loaded = space_frame(page).locator("#loaded")
    expect(loaded).not_to_be_empty(timeout=_UI_MS)
    first_load = loaded.inner_text()
    space_frame(page).get_by_label("Draft").fill(_DRAFT_TEXT)
    expect(parked_space_frames(page)).to_have_count(0)

    # Another page: the space's frame leaves the screen, still loaded.
    page.get_by_test_id("spaces-nav").click()
    expect(page.get_by_test_id("spaces-list")).to_be_visible(timeout=_UI_MS)
    expect(parked_space_frames(page)).to_have_count(1, timeout=_UI_MS)
    # A poll already on its way may still land; after that the page asks the server nothing.
    page.wait_for_timeout(1_500)  # custom-lint: disable=sleep-then-assert -- settles first
    polls_before = len(polls)
    page.wait_for_timeout(_QUIET_MS)  # custom-lint: disable=sleep-then-assert -- absence
    assert len(polls) == polls_before, polls[polls_before:]

    # Back from the Spaces list: the same page, with the draft, polling again.
    with page.expect_request(
        lambda request: request.url.endswith(f"/{space_id}/rpc"), timeout=_UI_MS
    ):
        open_from_spaces_list()
    expect(space_frame(page).get_by_label("Draft")).to_have_value(_DRAFT_TEXT, timeout=_UI_MS)
    expect(space_frame(page).locator("#loaded")).to_have_text(first_load)
    expect(parked_space_frames(page)).to_have_count(0)

    # Docked beside its session it is the same page still.
    page.get_by_role("complementary", name="Workspace").get_by_role(
        "button", name="Open session"
    ).click()
    expect(page).to_have_url(f"{base}/c/{session_id}", timeout=_UI_MS)
    expect(space_frame(page).get_by_label("Draft")).to_have_value(_DRAFT_TEXT, timeout=_UI_MS)
    expect(space_frame(page).locator("#loaded")).to_have_text(first_load)
