"""Diagnosis only, never merged: opens the link picker and presses Escape as the real test does,
many times, recording when the page starts listening for Escape."""

from __future__ import annotations

import json
import time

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


@pytest.mark.timeout(290)
@pytest.mark.parametrize("slowdown", [1, 4])
def test_escape_right_after_the_picker_takes_focus(
    page: Page,
    unlinked_pull_request_session: PullRequestSession,  # noqa: F811
    slowdown: int,
) -> None:
    page.add_init_script(_RECORD)
    page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slowdown})
    picker = page.get_by_role("combobox", name="Link a pull request")
    lost, kept = [], []
    began = time.monotonic()
    while time.monotonic() - began < 220:
        sidebar = _open_pull_request_list(page, unlinked_pull_request_session)
        button = sidebar.get_by_role("button", name="Link a PR", exact=True).first
        expect(button).to_be_enabled(timeout=60_000)
        button.click()
        expect(picker).to_be_focused(timeout=10_000)
        picker.press("Escape")
        page.wait_for_timeout(1_500)
        open_still = picker.count() > 0
        log = page.evaluate("window.__log")
        start = next(entry["at"] for entry in log if entry["kind"] == "focus")
        shown = [
            f"{e['kind']}{round(e['at'] - start)}"
            + "".join(f" {k}={e[k]}" for k in ("live", "tips", "what") if k in e)
            for e in log
            if e["at"] > start - 1500
        ]
        if open_still:
            shown.append(page.evaluate(_LAYERS))
            picker.press("Escape")
            page.wait_for_timeout(1_000)
            shown.append(f"second Escape closed it: {picker.count() == 0}")
        (lost if open_still else kept).append(shown)
    pytest.fail(
        f"ESC slowdown={slowdown} lost={len(lost)} kept={len(kept)}\n"
        + "\n".join(f"ESC lost {json.dumps(entry)}" for entry in lost[:6])
        + "\n"
        + "\n".join(f"ESC kept {json.dumps(entry)}" for entry in kept[:3])
    )
