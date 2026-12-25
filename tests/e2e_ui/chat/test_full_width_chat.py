"""E2E: the Full-width chat setting lets the chat column fill a wide pane.

By default the transcript and composer sit in a centered reading column
(``CHAT_COLUMN_WIDTH`` in ``web/src/pages/chatLayout.ts``) and assistant prose
is capped at 80ch, so most of a wide window stays empty. Settings → Appearance →
Chat defaults → **Full-width chat** lets the column, the composer and assistant
prose span the chat pane instead. The choice is per device and must survive a
reload.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, ViewportSize, expect

_AGENT_NAME = "hello_world"

_PANE = ".session-chat-transcript"
_COLUMN = ".chat-conversation-content"
_COMPOSER = "[data-composer-card]"
_ASSISTANT_PARAGRAPH = '[data-testid="message-bubble"][data-role="assistant"] .chat-markdown > p'

# Long enough to wrap at any column width the test measures, so the paragraph's
# box is as wide as its cap allows.
_PROSE = " ".join(["Wide screens should be able to use the whole chat pane."] * 40)

# Room for the column's own side padding (at most 1.75rem each side) and rounding.
_PANE_SLACK_PX = 64


def _width(page: Page, selector: str) -> float:
    """Return the rendered width of the last element matching *selector*."""
    return page.locator(selector).last.evaluate("el => el.getBoundingClientRect().width")


def _open_session(page: Page, base_url: str, session_id: str) -> None:
    """Load the session with the Workspace panel collapsed and the seeded prose rendered.

    The panel would otherwise take a third of a 1440px window; the chat pane only
    has spare width to fill once it is collapsed.
    """
    page.goto(f"{base_url}/c/{session_id}")
    paragraph = page.locator(_ASSISTANT_PARAGRAPH).last
    expect(paragraph).to_be_visible(timeout=30_000)
    expect(paragraph).to_contain_text("whole chat pane")
    expect(page.locator(_COMPOSER).last).to_be_visible(timeout=30_000)
    workspace = page.get_by_role("complementary", name="Workspace")
    if workspace.count():
        workspace.get_by_role("button", name="Close right panel", exact=True).click()
    expect(workspace).to_have_count(0)
    _wait_for_stable_width(page, _PANE)


def _wait_for_stable_width(page: Page, selector: str) -> None:
    """Wait until *selector*'s width holds still across a few frames (panel transitions)."""
    page.wait_for_function(
        """(selector) => {
            const el = document.querySelector(selector);
            if (!el) return false;
            const w = el.getBoundingClientRect().width;
            const prev = window.__fullWidthChatPrev;
            window.__fullWidthChatPrev = w;
            window.__fullWidthChatSame = prev === w ? (window.__fullWidthChatSame || 0) + 1 : 0;
            return window.__fullWidthChatSame >= 5;
        }""",
        arg=selector,
        polling="raf",
        timeout=10_000,
    )


@pytest.mark.parametrize(
    "viewport",
    [
        pytest.param({"width": 1440, "height": 900}, id="1440"),
        pytest.param({"width": 2560, "height": 1440}, id="2560"),
    ],
)
def test_full_width_chat_setting_fills_wide_pane(
    page: Page,
    seeded_session: tuple[str, str],
    viewport: ViewportSize,
) -> None:
    """Turning on Full-width chat widens the column, composer and prose to the pane."""
    base_url, session_id = seeded_session
    httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={
            "type": "external_assistant_message",
            "data": {"agent": _AGENT_NAME, "text": _PROSE},
        },
        timeout=10.0,
    ).raise_for_status()

    page.set_viewport_size(viewport)
    _open_session(page, base_url, session_id)

    # Positive control: by default the reading column leaves the wide pane mostly empty.
    pane = _width(page, _PANE)
    assert _width(page, _COLUMN) < pane * 0.8, "default reading column already fills the pane"

    page.goto(f"{base_url}/settings/appearance")
    toggle = page.get_by_test_id("full-width-chat-toggle")
    expect(toggle).to_be_visible(timeout=30_000)
    expect(toggle).to_have_attribute("aria-checked", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "true")

    # A fresh load proves the preference is persisted and applied before render.
    _open_session(page, base_url, session_id)
    pane = _width(page, _PANE)
    column = _width(page, _COLUMN)
    composer = _width(page, _COMPOSER)
    paragraph = _width(page, _ASSISTANT_PARAGRAPH)
    widths = f"pane={pane} column={column} composer={composer} paragraph={paragraph}"
    assert column >= pane - 1, f"chat column does not fill the pane: {widths}"
    assert composer >= pane - _PANE_SLACK_PX - 32, f"composer stays narrow: {widths}"
    assert paragraph >= pane - _PANE_SLACK_PX - 32, f"assistant prose stays capped: {widths}"
