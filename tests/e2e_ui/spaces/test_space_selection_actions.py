"""E2E: a selection inside a space offers Reply without a mouse release.

A space's text is selected inside its sandboxed frame, and the host shows Reply,
Ask in side chat and Add comment for it. The SDK used to report a selection only
after a mouse release or a Shift release, so a keyboard selection (Ctrl+A) and a
selection that changes without any release (what a touch long-press or a moved
selection handle produces) offered nothing. These drive the real SPA, the frame's
SDK bridge and the host popup:

- keyboard only: Tab into the frame, Ctrl+A, and the actions appear, announced
  in the live region, and Tab from the frame reaches Reply;
- touch emulation: a tap focuses the frame, then the page selects text
  programmatically while no mouse, pointer or touch release is delivered, and the
  actions still appear.

No LLM runs; the space is published straight through the revisions API.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Frame, Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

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


@pytest.fixture(scope="module")
def spaces_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Run a server with ``OMNIGENT_FEATURES=spaces`` and yield its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("selection_actions_server"),
        env={
            "OMNIGENT_FEATURES": "spaces",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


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


def _open_space(page: Page, base: str) -> Frame:
    page.goto(f"{base}/space/{_published_space(base)}")
    expect(page.locator("iframe[sandbox]")).to_be_visible(timeout=_UI_MS)
    # The frame loads its SDK and the host's handshake before the page is ready for selections.
    frame = next(f for f in page.frames if f != page.main_frame)
    expect(frame.locator("#story")).to_be_visible(timeout=_UI_MS)
    page.wait_for_timeout(500)
    return frame


def _select_story_text(frame: Frame) -> None:
    """Select the story sentence as the page's own code would: no pointer or key event."""
    frame.evaluate(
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
    story_frame = _open_space(page, spaces_server)
    frame_element = page.locator("iframe[sandbox]")

    # Keyboard only: Tab until the frame itself has focus, then select everything inside it.
    frame_element.focus()
    expect(frame_element).to_be_focused()
    page.keyboard.press("Control+a")

    # No mouse release and no Shift release follows; the selection alone must offer the actions.
    expect(page.get_by_role("button", name=_REPLY)).to_be_visible(timeout=5_000)
    expect(page.get_by_role("status").filter(has_text="Text selected")).to_have_text(
        "Text selected. Actions: Reply, Ask in side chat, Add comment."
    )
    assert "Quarterly signups" in story_frame.evaluate("() => String(window.getSelection())")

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
    frame = _open_space(page, spaces_server)
    box = page.locator("iframe[sandbox]").bounding_box()
    assert box is not None

    # A tap focuses the frame, as a touch on the space does.
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] - 80)
    expect(page.locator("iframe[sandbox]")).to_be_focused()
    # The tap's caret reports after a pause; let it settle so only the selection below reports.
    page.wait_for_timeout(500)

    # Count the releases the page receives from here on; a selection made now must need none.
    frame.evaluate(
        """() => {
          window.__releases = [];
          for (const type of ['mouseup', 'pointerup', 'touchend']) {
            document.addEventListener(type, () => window.__releases.push(type), true);
          }
        }"""
    )
    _select_story_text(frame)

    expect(page.get_by_role("button", name=_REPLY)).to_be_visible(timeout=5_000)
    assert frame.evaluate("() => window.__releases") == []
