"""Temporary probe: does the link picker lose an Escape pressed right after it takes focus."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.github.test_new_pull_request_page import (
    PullRequestSession,
    _open_pull_request_list,
    unlinked_pull_request_session,  # noqa: F401
)

_RECORD = """
(() => {
  window.__log = [];
  const note = (...entry) => window.__log.push([Math.round(performance.now()), ...entry]);
  const add = Document.prototype.addEventListener;
  document.addEventListener = function (kind, ...rest) {
    if (kind === "keydown") note("keydown listener added");
    return add.call(this, kind, ...rest);
  };
  for (const kind of ["focusin", "keydown"])
    add.call(document, kind, (e) => note(kind, e.key ?? e.target.getAttribute("role")), true);
  add.call(document, "keydown", (e) => note("after keydown", e.defaultPrevented));
  let seen = "";
  const layers = () =>
    [...document.querySelectorAll("[role=dialog],[role=tooltip],[data-slot=tooltip-content]")]
      .map((el) => `${el.getAttribute("role") ?? "tip"}:${el.dataset.state}`)
      .join(" ");
  const options = { subtree: true, childList: true, attributeFilter: ["data-state"] };
  new MutationObserver(() => {
    const now = layers();
    if (now !== seen) note("layers", (seen = now));
  }).observe(document, { ...options, attributes: true });
})();
"""


@pytest.mark.parametrize("throttle", [1, 6])
def test_escape_right_after_focus(
    page: Page,
    unlinked_pull_request_session: PullRequestSession,  # noqa: F811
    throttle: int,
) -> None:
    page.add_init_script(_RECORD)
    sidebar = _open_pull_request_list(page, unlinked_pull_request_session)
    button = sidebar.get_by_role("button", name="Link a PR", exact=True).first
    expect(button).to_be_enabled(timeout=60_000)
    page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": throttle})
    picker = page.get_by_role("combobox", name="Link a pull request")
    lost = 0
    for _ in range(20):
        page.reload()
        page.mouse.move(400, 500)
        expect(button).to_be_enabled(timeout=60_000)
        button.click()
        expect(picker).to_be_focused(timeout=10_000)
        picker.press("Escape")
        page.wait_for_timeout(1_200)
        if picker.count():
            lost += 1
            if lost <= 2:
                print("ESCLOG", throttle, json.dumps(page.evaluate("window.__log")))
    print("ESCLOG total", throttle, lost, "of 20")
    assert not lost
