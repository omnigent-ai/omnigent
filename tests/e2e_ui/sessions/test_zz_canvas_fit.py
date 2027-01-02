"""Diagnosis only, never merged: click a canvas card, fit the view at different moments, and
record whether the clicked card is still drawn."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.sessions.test_canvas_page import _stub_server_info
from tests.e2e_ui.sessions.test_canvas_selected_highlight_persists import _create_session

_STATE = """() => {
  const flow = document.querySelector('[data-testid="canvas-flow"]').getBoundingClientRect();
  const nodes = [...document.querySelectorAll('.react-flow__node')].map((n) => {
    const b = n.getBoundingClientRect();
    return [Math.round(b.left - flow.left), Math.round(b.top - flow.top), Math.round(b.width)];
  });
  return { width: flow.width, height: flow.height, drawn: nodes.length,
    view: document.querySelector('.react-flow__viewport').style.transform,
    right: Math.max(...nodes.map((n) => n[0] + n[2])), left: Math.min(...nodes.map((n) => n[0])) };
}"""

# Clicks the card, then the fit button after the given delay, without Playwright's own waits.
_CLICK_THEN_FIT = """([id, delay]) => {
  const node = document.querySelector(`[data-testid="rf__node-${id}"]`);
  node.querySelector('[data-testid="session-card"]').click();
  setTimeout(() => document.querySelector('[aria-label="Fit view"]').click(), delay);
}"""


@pytest.mark.timeout(290)
def test_fit_after_a_card_click(page: Page, live_server: str) -> None:
    target = _create_session(live_server, "Canvas highlight target")
    for index in range(26):
        _create_session(live_server, f"Canvas filler {index}")
    _stub_server_info(page, canvas=True)
    node = page.get_by_test_id(f"rf__node-{target}")
    results = []
    for delay in ["real", 0, 20, 60, 100, 130, 180, 250, 400] * 3:
        page.goto(f"{live_server}/canvas")
        expect(node).to_be_visible(timeout=30_000)
        expect(page.get_by_role("status", name="Loading sessions")).to_have_count(0)
        before = page.evaluate(_STATE)
        if delay == "real":
            node.get_by_test_id("session-card").click()
            page.get_by_role("button", name="Fit view").click()
        else:
            page.evaluate(_CLICK_THEN_FIT, [target, delay])
        page.wait_for_timeout(1_500)
        results.append(
            {
                "delay": delay,
                "lost": node.count() == 0,
                "before": before,
                "after": page.evaluate(_STATE),
            }
        )
    lost = [r for r in results if r["lost"] or r["after"]["drawn"] < 27]
    pytest.fail(
        f"FIT lost={len(lost)} of {len(results)} delays={[r['delay'] for r in lost]}\n"
        + "\n".join(f"FIT {json.dumps(r)}" for r in (lost[:6] + results[:9]))
    )
