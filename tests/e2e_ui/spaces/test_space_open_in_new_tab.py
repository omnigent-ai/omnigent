"""E2E: a space link opened in a new tab shows the opening screen, not the session first.

The link's page starts the open, and the session it moves to (or New session, for a space with
no session yet) stays hidden until the space's frame is on screen beside it. This samples the
page on every animation frame while it opens and checks that, until the space's frame appears,
no composer is in the DOM before the opening screen does and the topmost element at the centre of
the page is the opening screen. A space's page is static, so no LLM or host runs.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.spaces.space_setup import STORY, published_space, space_with_session, story

_UI_MS = 20_000
# Records the page on every animation frame: whether the opening screen shows, whether a composer
# is in the DOM, whether a space frame is, and what is on top at the centre of the page.
_RECORDER = r"""
(() => {
  const OPENING = '[data-testid="space-opening-screen"]';
  window.__frames = [];
  const sample = () => {
    const opening = document.querySelector(OPENING);
    const composer = document.querySelector('textarea');
    const frame = document.querySelector('iframe[title^="Space:"]') !== null;
    const top = document.elementFromPoint(window.innerWidth / 2, window.innerHeight / 2);
    window.__frames.push({
      onSessionRoute: !location.pathname.startsWith('/space/'),
      opening: opening !== null,
      composer: composer !== null,
      frame,
      centreInOpening: top !== null && top.closest(OPENING) !== null,
      centreTag: top ? top.tagName.toLowerCase() : null,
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
    # The opening screen gives way once the space is on screen, and the space's page shows.
    expect(page.get_by_test_id("space-opening-screen")).to_have_count(0, timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(story(page)).to_be_visible()

    frames = page.evaluate("window.__frames")
    first_frame = next((i for i, f in enumerate(frames) if f["frame"]), None)
    assert first_frame is not None, "the space's frame never appeared"
    before_frame = frames[:first_frame]
    # The session page (its chat, or New session's composer) is not on the screen before the
    # space appears: the centre of the page is the opening screen whenever the session route shows.
    exposed = [f for f in before_frame if f["onSessionRoute"] and not f["centreInOpening"]]
    assert not exposed, f"session page showed before the space: {json.dumps(exposed[:3])}"
    first_opening = next((i for i, f in enumerate(before_frame) if f["opening"]), None)
    assert first_opening is not None, "the opening screen never showed before the space"
    first_composer = next((i for i, f in enumerate(before_frame) if f["composer"]), None)
    assert first_composer is None or first_composer > first_opening, (
        "the composer mounted before the opening screen"
    )
