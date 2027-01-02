"""Diagnosis only, never merged: opens the link picker and presses Escape as the real test does,
many times, recording when the page starts listening for Escape."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.github.test_new_pull_request_page import (  # noqa: F401
    PullRequestSession,
    _open_pull_request_list,
    unlinked_pull_request_session,
)

_RECORD = """
(() => {
  const log = (window.__log = []);
  const note = (kind, extra) => log.push({ kind, at: performance.now(), ...extra });
  const live = new Set();
  const capture = (options) => options === true || !!(options && options.capture);
  const add = document.addEventListener.bind(document);
  const remove = document.removeEventListener.bind(document);
  document.addEventListener = (type, listener, options) => {
    if (type === "keydown" && capture(options)) {
      live.add(listener);
      note("listen", { live: live.size });
    }
    return add(type, listener, options);
  };
  document.removeEventListener = (type, listener, options) => {
    if (type === "keydown" && capture(options) && live.delete(listener))
      note("unlisten", { live: live.size });
    return remove(type, listener, options);
  };
  const tips = () => document.querySelectorAll('[data-slot="tooltip-content"]').length;
  window.addEventListener("focusin", (event) => {
    if (event.target.getAttribute("role") === "combobox") note("focus", { tips: tips() });
  }, true);
  window.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    note("click", { what: button && (button.getAttribute("aria-label") || button.textContent) });
  }, true);
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") note("escape", { live: live.size, tips: tips() });
  }, true);
})();
"""

_LAYERS = """() => [...document.querySelectorAll(
  '[role=dialog],[role=menu],[role=listbox],[data-slot=tooltip-content]'
)].map((e) => `${e.getAttribute("role")} ${e.dataset.slot} ${e.dataset.state} ${
  e.textContent.slice(0, 60)}`).join(" | ")
  + " focus:" + document.activeElement.outerHTML.slice(0, 160)
"""


# The click lands right after the tooltip is asked to open, before it is drawn.
_CLICK_AS_THE_TOOLTIP_OPENS = """(button) => {
  const box = button.getBoundingClientRect();
  button.dispatchEvent(new PointerEvent("pointermove", {
    bubbles: true, pointerType: "mouse", clientX: box.x + 5, clientY: box.y + 5,
  }));
  setTimeout(() => button.click(), 0);
}"""


@pytest.mark.timeout(290)
def test_escape_after_a_click_as_the_tooltip_opens(
    page: Page,
    unlinked_pull_request_session: PullRequestSession,  # noqa: F811
) -> None:
    page.add_init_script(_RECORD)
    picker = page.get_by_role("combobox", name="Link a pull request")
    results = []
    for _ in range(15):
        sidebar = _open_pull_request_list(page, unlinked_pull_request_session)
        button = sidebar.get_by_role("button", name="Link a PR", exact=True).first
        expect(button).to_be_enabled(timeout=60_000)
        page.mouse.move(2, 2)
        button.evaluate(_CLICK_AS_THE_TOOLTIP_OPENS)
        expect(picker).to_be_focused(timeout=10_000)
        picker.press("Escape")
        page.wait_for_timeout(1_500)
        entry = {"lost": picker.count() > 0, "layers": page.evaluate(_LAYERS)}
        if entry["lost"]:
            picker.press("Escape")
            page.wait_for_timeout(1_000)
            entry["second_closed"] = picker.count() == 0
        results.append(entry)
    lost = [entry for entry in results if entry["lost"]]
    pytest.fail(
        f"ESC lost={len(lost)} of {len(results)}\n"
        + "\n".join(f"ESC {json.dumps(entry)}" for entry in (lost or results)[:4])
    )
