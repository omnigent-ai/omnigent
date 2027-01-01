"""Temporary probe: which late answer closes an Agent info panel opened by keyboard."""

from __future__ import annotations

import json
import time

import pytest
from playwright.sync_api import Page, Route

_RECORD = """
(() => {
  window.__log = [];
  const at = () => Math.round(performance.now());
  const attribute = (el, key) => el?.getAttribute?.(key);
  const name = (el) =>
    attribute(el, "data-testid") || attribute(el, "aria-label") || el?.tagName;
  for (const kind of ["focusin", "focusout", "pointerdown", "keydown"])
    document.addEventListener(kind, (e) => window.__log.push([at(), kind, name(e.target)]), true);
  const realFocus = HTMLElement.prototype.focus;
  HTMLElement.prototype.focus = function (...args) {
    const stack = (new Error().stack ?? "").split("\\n").slice(2, 6).join(" < ");
    window.__log.push([at(), "focus()", name(this), stack]);
    return realFocus.apply(this, args);
  };
  let open = null, trigger = null, composer = null;
  new MutationObserver(() => {
    const now = Boolean(document.querySelector('[data-testid="agent-info-panel"]'));
    const current = document.querySelector('[data-testid="agent-info-trigger"]');
    const box = document.querySelector('[aria-label="Message the agent"]');
    if (box !== composer) {
      composer = box;
      window.__log.push([at(), "composer replaced", Boolean(box)]);
    }
    if (now !== open) { open = now; window.__log.push([at(), "panel", now]); }
    if (current !== trigger) {
      trigger = current;
      window.__log.push([at(), "trigger replaced", Boolean(current)]);
    }
  }).observe(document, { subtree: true, childList: true });
})();
"""
_LATE = {
    "none": "**/v1/never",
    "agent": "**/v1/sessions/*/agent",
    "snapshot": "**/v1/sessions/*?*",
    "items": "**/v1/sessions/*/items*",
    "stream": "**/v1/sessions/*/stream*",
    "sessions": "**/v1/sessions?*",
    "projects": "**/v1/sessions/projects*",
    "resources": "**/v1/sessions/*/resources/**",
    "children": "**/v1/sessions/*/child_sessions*",
    "hosts": "**/v1/hosts*",
    "harnesses": "**/v1/harnesses*",
    "me": "**/v1/me*",
    "info": "**/v1/info",
}


@pytest.mark.parametrize("throttle", [1, 6])
@pytest.mark.parametrize("late", list(_LATE))
def test_panel_stays_open(
    page: Page, seeded_session: tuple[str, str], late: str, throttle: int
) -> None:
    base_url, session_id = seeded_session
    page.set_viewport_size({"width": 1280, "height": 480})
    page.add_init_script(_RECORD)

    def slow(route: Route) -> None:
        time.sleep(1.2)
        route.fallback()

    page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": throttle})
    page.goto(f"{base_url}/c/{session_id}")
    page.route(_LATE[late], slow)
    closed = []
    for _ in range(5):
        page.reload()
        page.get_by_role("button", name="Agent tools and policies").press("Enter")
        page.get_by_test_id("agent-info-panel").wait_for(state="visible")
        page.wait_for_timeout(2_500)
        if not page.get_by_test_id("agent-info-panel").is_visible():
            closed.append(page.evaluate("window.__log"))
    for log in closed[:2]:
        for entry in log:
            print("PANELLOG", late, throttle, json.dumps(entry))
    assert not closed, f"closed {len(closed)} of 8"
