"""UI e2e: sidebar keyboard chords in a real browser (#7).

Covers the two hook changes end to end:

- ``useSessionNumberHotkeys`` — in the browser, ``Ctrl/Cmd+Alt+<digit>`` jumps
  to the Nth session the sidebar lists, pinned rows first (plain ``Cmd+digit``
  is the native tab switch, so the browser path owns the Alt chord and matches
  ``e.code``).
- Sessions 10–18 take ``Ctrl/Cmd+Alt+Shift+<digit>``; holding the command key
  labels those rows with their chord, and the chord opens the tenth row.
- ``useSidebarToggleHotkeys`` — ``Ctrl/Cmd+Alt+[`` toggles the left sidebar
  (exercising the handler, AltGraph guard included, on a real keydown). The
  sidebar collapses by animating its width to zero rather than unmounting, so
  the assertion is on the sidebar ``aside``'s rendered width, not its
  visibility.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import _create_runner_bound_session, _server_state
from tests.e2e_ui.sessions._sidebar_helpers import patch_session, sidebar_row

# Mirrors PINNED_CONVERSATION_IDS_STORAGE_KEY in web/src/shell/sidebarNav.ts —
# pins are client-side state, so the test seeds them where the app reads them.
_PINNED_KEY = "omnigent:pinned-conversation-ids"

# Width of the sidebar itself — it's what the collapse chord animates (→0),
# and it's robust to the inner search control's markup. The old search input
# shrank to zero with the rail; the Search button (a flex item) floors at its
# content width, so probe the collapsing container instead.
_SIDEBAR_WIDTH_JS = """
() => {
  const el = document.querySelector('aside[aria-label="Conversations"]');
  return el ? el.getBoundingClientRect().width : -1;
}
"""


def test_numeric_chord_jumps_to_pinned_session(
    page: Page, live_server: str, seeded_session: tuple[str, str]
) -> None:
    base_url, session_id = seeded_session
    # Pin the seeded session before the app boots (pins live in localStorage).
    page.add_init_script(
        f"window.localStorage.setItem({_PINNED_KEY!r}, {json.dumps(json.dumps([session_id]))})"
    )
    page.goto(base_url)
    # The hook reads the RENDERED Pinned section — wait for it (it only
    # appears once the session list has loaded and the pin resolved).
    expect(page.get_by_text("Pinned", exact=True)).to_be_visible(timeout=30_000)

    page.keyboard.press("Control+Alt+Digit1")
    page.wait_for_url(f"**/c/{session_id}", timeout=15_000)


# Record at the viewport's size, so the small hint chips stay legible.
_FULL_SIZE_VIDEO = pytest.mark.browser_context_args(
    record_video_size={"width": 1280, "height": 720}
)


@pytest.fixture
def nineteen_titled_sessions(live_server: str) -> Iterator[list[str]]:
    """Create "Session 19" … "Session 1", so the newest, "Session 1", lists first."""
    runner_id = str(_server_state["runner_id"])
    session_ids: list[str] = []
    try:
        for number in range(19, 0, -1):
            session_id = _create_runner_bound_session(live_server, runner_id)
            session_ids.append(session_id)
            patch_session(live_server, session_id, title=f"Session {number}")
        yield list(reversed(session_ids))
    finally:
        for session_id in session_ids:
            httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)


@_FULL_SIZE_VIDEO
def test_second_nine_chord_jumps_to_tenth_session(
    request: pytest.FixtureRequest, live_server: str, nineteen_titled_sessions: list[str]
) -> None:
    tenth_session_id = nineteen_titled_sessions[9]
    page: Page = request.getfixturevalue("page")
    page.goto(live_server)
    tenth_row = sidebar_row(page, tenth_session_id)
    expect(tenth_row).to_contain_text("Session 10", timeout=30_000)
    tenth_row.scroll_into_view_if_needed()

    # Holding the command key labels the rows with their chords.
    page.keyboard.down("Control")
    hint = tenth_row.locator("[data-session-shortcut-hint]")
    expect(hint).to_have_text("CtrlAlt⇧1", timeout=5_000)
    expect(
        sidebar_row(page, nineteen_titled_sessions[0]).locator("[data-session-shortcut-hint]")
    ).to_have_text("CtrlAlt1")
    expect(
        sidebar_row(page, nineteen_titled_sessions[18]).locator("[data-session-shortcut-hint]")
    ).to_have_count(0)
    page.wait_for_timeout(1_500)

    page.keyboard.press("Alt+Shift+Digit1")
    page.keyboard.up("Control")
    page.wait_for_url(f"**/c/{tenth_session_id}", timeout=15_000)
    conversation_header = page.get_by_role("navigation", name="Conversation")
    expect(conversation_header.get_by_role("button", name="Session 10")).to_be_visible(
        timeout=15_000
    )
    page.wait_for_timeout(1_500)


@_FULL_SIZE_VIDEO
def test_shortcuts_dialog_lists_second_nine(
    request: pytest.FixtureRequest, live_server: str
) -> None:
    page: Page = request.getfixturevalue("page")
    page.goto(live_server)
    expect(page.get_by_test_id("sidebar-search-button")).to_be_visible(timeout=30_000)

    page.keyboard.press("Control+Slash")
    dialog = page.get_by_role("dialog")
    row = dialog.get_by_text("Jump to a sidebar session (10–18)", exact=True)
    expect(row).to_be_visible(timeout=10_000)
    row.scroll_into_view_if_needed()
    expect(dialog.get_by_text("Jump to a sidebar session (1–9)", exact=True)).to_be_visible()
    page.wait_for_timeout(2_000)


def test_bracket_chord_toggles_left_sidebar(page: Page, live_server: str) -> None:
    page.goto(live_server)
    expect(page.get_by_test_id("sidebar-search-button")).to_be_visible(timeout=30_000)
    expanded_width = page.evaluate(_SIDEBAR_WIDTH_JS)
    assert expanded_width > 100, f"sidebar unexpectedly narrow at start ({expanded_width}px)"

    # Collapse: the sidebar animates its width to zero.
    page.keyboard.press("Control+Alt+BracketLeft")
    page.wait_for_function(f"() => ({_SIDEBAR_WIDTH_JS})() < 80", timeout=10_000)
    # Expand again.
    page.keyboard.press("Control+Alt+BracketLeft")
    page.wait_for_function(f"() => ({_SIDEBAR_WIDTH_JS})() > 100", timeout=10_000)
