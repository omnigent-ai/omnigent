"""Diagnosis only, never merged: the real journey, with the live stream opening late after the
reload, as on a busy machine, so the sub-agent's result is saved in the gap."""

from __future__ import annotations

import pytest
from playwright.sync_api import BrowserContext

from tests.e2e_ui.chat.test_subagent_wake_loss import (  # noqa: F401
    test_subagent_result_reaches_parent_chat_after_server_blip,
    wake_loss_stack,
)

_LATE_STREAM = """
(() => {
  const real = window.fetch.bind(window);
  const reloaded = performance.getEntriesByType("navigation")[0]?.type === "reload";
  window.fetch = async (input, init) => {
    const path = new URL(String(input.url || input), location.href).pathname;
    if (reloaded && path.endsWith("/stream") && !window.__held) {
      window.__held = true;
      await new Promise((done) => setTimeout(done, DELAY));
    }
    return real(input, init);
  };
})();
"""


@pytest.fixture(autouse=True, params=[5_000, 10_000])
def _late_stream(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    new_page = BrowserContext.new_page

    def page_with_late_stream(self: BrowserContext, *args: object, **kwargs: object):
        self.add_init_script(_LATE_STREAM.replace("DELAY", str(request.param)))
        return new_page(self, *args, **kwargs)

    monkeypatch.setattr(BrowserContext, "new_page", page_with_late_stream)
