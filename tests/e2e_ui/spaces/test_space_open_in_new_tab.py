"""E2E: a fresh space link covers its destination session until the space is on screen.

Covers the existing-session and New-session destinations, without a model or host.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.spaces.space_setup import STORY, published_space, space_with_session, story

_UI_MS = 20_000
_OPENING = '[data-testid="space-opening-screen"]'
# Records the page on every animation frame: whether the opening screen shows, whether a space
# frame is in the DOM, whether the centre and the sidebar are the opening screen, and whether the
# session's composer is what the viewer would see at its own centre.
_RECORDER = r"""
(() => {
  const OPENING = '[data-testid="space-opening-screen"]';
  window.__frames = [];
  const sample = () => {
    const composer = document.querySelector('textarea');
    const at = (x, y) => document.elementFromPoint(x, y);
    const centre = at(window.innerWidth / 2, window.innerHeight / 2);
    const sidebar = at(40, window.innerHeight / 2);
    let composerExposed = false;
    if (composer) {
      const r = composer.getBoundingClientRect();
      const top = at(r.x + r.width / 2, r.y + r.height / 2);
      composerExposed = top !== null && (top === composer || composer.contains(top));
    }
    window.__frames.push({
      opening: document.querySelector(OPENING) !== null,
      frame: document.querySelector('iframe[title^="Space:"]') !== null,
      centreInOpening: centre !== null && centre.closest(OPENING) !== null,
      sidebarInOpening: sidebar !== null && sidebar.closest(OPENING) !== null,
      composerExposed,
    });
    requestAnimationFrame(sample);
  };
  requestAnimationFrame(sample);
})();
"""


@pytest.mark.parametrize("with_session", [True, False], ids=["existing-session", "new-session"])
def test_space_link_in_new_tab_shows_opening_screen_until_space_is_shown(
    page: Page, spaces_server: str, with_session: bool
) -> None:
    base = spaces_server
    name = f"Opening {'linked' if with_session else 'fresh'} {id(page) % 100000}"
    if with_session:
        space_id, _ = space_with_session(base, name)
    else:
        space_id = published_space(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.add_init_script(_RECORDER)

    page.goto(f"{base}/space/{space_id}", wait_until="commit")
    # Once the space's page shows, the opening screen gives way and the page is visible.
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(page.get_by_test_id("space-opening-screen")).to_have_count(0, timeout=_UI_MS)
    expect(story(page)).to_be_visible()

    frames = page.evaluate("window.__frames")
    first_opening = next((i for i, f in enumerate(frames) if f["opening"]), None)
    first_frame = next((i for i, f in enumerate(frames) if f["frame"]), None)
    assert first_opening is not None, "the opening screen never showed"
    assert first_frame is not None, "the space's frame never appeared"
    # The session's composer is never what the viewer sees, from the first sample to the last.
    exposed = [i for i, f in enumerate(frames) if f["composerExposed"]]
    assert not exposed, (
        f"session composer showed at samples {exposed[:3]}: {json.dumps(frames[exposed[0]])}"
    )
    # While the opening screen shows, it is on top of the page, sidebar included.
    uncovered = [
        i
        for i, f in enumerate(frames)
        if f["opening"] and not (f["centreInOpening"] and f["sidebarInOpening"])
    ]
    assert not uncovered, f"page showed beneath the opening screen at samples {uncovered[:3]}"
    assert first_opening <= first_frame, "the space's frame came before the opening screen"
