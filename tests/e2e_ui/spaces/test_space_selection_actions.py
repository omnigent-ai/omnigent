"""Selection delivery through the sandboxed SDK bridge, and keyboard access to host actions.

Publishes a static space without an LLM. The space's own document is nested in the host
document that embeds it, so the test reaches it through two frames. Touch is approximated:
the test taps to focus the space and selects programmatically, so no native long-press or
handle drag runs.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Frame, Locator, Page, expect

_REPLY = re.compile(r"^Reply")
_UI_MS = 20_000
_SELECTED_TEXT = "Quarterly signups climbed sharply after the spring launch."
_PHONE_390 = pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
)

_PAGE_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Selection probe</title>
<style>body{font:16px system-ui;margin:16px;color:#222;background:#fff}
button{padding:8px 12px}</style>
</head><body><h1>Selection probe</h1>
<p id="story">Quarterly signups climbed sharply after the spring launch.</p>
<button id="other">Other</button></body></html>"""


def _published_space(base: str) -> str:
    space = httpx.post(f"{base}/v1/spaces", json={"name": "Selection probe"}, timeout=10.0)
    space.raise_for_status()
    space_id = space.json()["id"]
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={"html": _PAGE_HTML, "sdk_version": 1, "capabilities": [], "collections": {}},
        timeout=15.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=15.0,
    )
    published.raise_for_status()
    return str(space_id)


def _host_frame_element(page: Page) -> Locator:
    """The host document's iframe, which the app mounts on the page."""
    return page.locator("iframe[sandbox]")


def _space_frame_element(page: Page) -> Locator:
    """The space's iframe, inside the host document."""
    return page.frame_locator("iframe[sandbox]").locator("iframe[sandbox]")


def _open_space(page: Page, base: str) -> Frame:
    page.goto(f"{base}/space/{_published_space(base)}")
    expect(_host_frame_element(page)).to_be_visible(timeout=_UI_MS)
    expect(
        page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]").locator("#story")
    ).to_be_visible(timeout=_UI_MS)
    host_frame = next(f for f in page.frames if f.parent_frame == page.main_frame)
    space_frame = next(f for f in page.frames if f.parent_frame == host_frame)
    # Selections are reported only once the space's SDK has connected to the host.
    space_frame.evaluate("() => window.omnigent.connect().then(() => true)")
    return space_frame


def _select_story_text(space_frame: Frame) -> None:
    """Select the story sentence as the page's own code would: no pointer or key event."""
    space_frame.evaluate(
        """(text) => {
          const node = document.getElementById('story').firstChild;
          const start = node.textContent.indexOf(text);
          // One replacement, so the page sees a single non-collapsed change and no caret step.
          window.getSelection().setBaseAndExtent(node, start, node, start + text.length);
        }""",
        _SELECTED_TEXT,
    )


def _focused(page: Page) -> dict | None:
    """The focused element in the host document, or None when focus is in the frame."""
    return page.evaluate(
        """() => {
          const active = document.activeElement;
          if (!active || active === document.body) return null;
          return {tag: active.tagName, name: (active.textContent || '').trim()};
        }"""
    )


def test_keyboard_selection_offers_reply_and_reaches_it_by_tab(
    page: Page, spaces_server: str
) -> None:
    space_frame = _open_space(page, spaces_server)
    space_element = _space_frame_element(page)

    # Keyboard only: focus the space's frame, then select everything inside it.
    space_element.focus()
    expect(space_element).to_be_focused()
    page.keyboard.press("Control+a")

    # No mouse release and no Shift release follows; the selection alone must offer the actions.
    expect(page.get_by_role("button", name=_REPLY)).to_be_visible(timeout=5_000)
    expect(page.get_by_role("status").filter(has_text="Text selected")).to_have_text(
        "Text selected. Actions: Reply, Ask in side chat, Add comment."
    )
    assert "Quarterly signups" in space_frame.evaluate("() => String(window.getSelection())")

    # The actions are reachable from the frame by Tab, not only by pointer.
    for _ in range(20):
        page.keyboard.press("Tab")
        focused = _focused(page)
        if focused and focused["tag"] == "BUTTON" and focused["name"].startswith("Reply"):
            break
    else:
        pytest.fail("Tab from the frame never reached the Reply action")


@_PHONE_390
def test_touch_emulated_selection_offers_reply_without_a_release(
    page: Page, spaces_server: str
) -> None:
    space_frame = _open_space(page, spaces_server)
    space_element = _space_frame_element(page)
    box = space_element.bounding_box()
    assert box is not None

    # A tap focuses the space's frame, as a touch on the space does.
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    expect(space_element).to_be_focused()
    # The tap's caret reports after a pause; let it settle so only the selection below reports.
    page.wait_for_timeout(500)

    # Count the releases the page receives from here on; a selection made now must need none.
    space_frame.evaluate(
        """() => {
          window.__releases = [];
          for (const type of ['mouseup', 'pointerup', 'touchend']) {
            document.addEventListener(type, () => window.__releases.push(type), true);
          }
        }"""
    )
    _select_story_text(space_frame)

    expect(page.get_by_role("button", name=_REPLY)).to_be_visible(timeout=5_000)
    assert space_frame.evaluate("() => window.__releases") == []
