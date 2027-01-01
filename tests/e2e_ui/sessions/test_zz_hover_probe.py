"""Temporary probe: why a hover on the sidebar button can be lost."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.sessions.test_sidebar_toggle_hotkeys import _CONVERSATIONS, _LEFT_CHORD

_LOG = """
() => {
  window.__log = [];
  const at = () => Math.round(performance.now());
  for (const kind of ["pointerenter", "pointerleave"]) {
    document.addEventListener(kind, (event) => {
      const button = event.target?.closest?.(".chat-header-sidebar-toggle");
      if (!button || event.target !== button) return;
      const box = button.getBoundingClientRect();
      window.__log.push([at(), kind, Math.round(event.clientX), Math.round(box.x)]);
    }, true);
  }
  let last = null, lastX = null;
  const tick = () => {
    const button = document.querySelector(".chat-header-sidebar-toggle");
    const x = button ? Math.round(button.getBoundingClientRect().x) : null;
    if (button !== last) window.__log.push([at(), button ? "mounted" : "gone", x]);
    else if (x !== lastX) window.__log.push([at(), "moved", x]);
    last = button; lastX = x;
    requestAnimationFrame(tick);
  };
  tick();
}
"""


@pytest.mark.parametrize("rate", [1, 4, 8])
def test_hover_probe(page: Page, seeded_session: tuple[str, str], rate: int) -> None:
    page.emulate_media(color_scheme="dark")
    base_url, session_id = seeded_session
    lost = 0
    for attempt in range(12):
        page.mouse.move(0, 0)
        page.goto("about:blank")
        page.goto(f"{base_url}/c/{session_id}")
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": rate})
        expect(page.get_by_role("complementary", name="Workspace")).to_be_visible(timeout=30_000)
        page.evaluate(_LOG)
        sidebar = page.locator(_CONVERSATIONS)
        page.keyboard.press(_LEFT_CHORD)
        try:
            expect(sidebar).to_have_attribute("data-collapsed", "true", timeout=3_000)
        except AssertionError:
            print(f"HOVERLOG rate={rate} attempt={attempt} chord lost")
            continue
        page.get_by_role("button", name="Open sidebar").hover()
        page.wait_for_timeout(2_000)
        peek = "is-peek" in (sidebar.get_attribute("class") or "").split()
        lost += not peek
        if not peek or attempt == 0:
            print(
                f"HOVERLOG rate={rate} attempt={attempt} peek={peek}",
                page.evaluate("window.__log"),
            )
        cdp.detach()
    print(f"HOVERLOG rate={rate} lost={lost}")
    raise AssertionError("probe done")
