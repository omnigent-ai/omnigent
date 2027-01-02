"""Diagnosis only, never merged: the real test, with the list read after the send answering as a
server would just before the turn starts, a little late."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page

from tests.e2e_ui.sessions.test_background_work_notifications import (  # noqa: F401
    test_turn_end_waits_for_background_work,
)

_STALE_LIST = """
(() => {
  const real = window.fetch.bind(window);
  let sent = false;
  window.fetch = async (input, init) => {
    const url = String(input.url || input);
    if (init && init.method === "POST" && url.endsWith("/events")) sent = true;
    const late = sent && new URL(url, location.href).pathname === "/v1/sessions";
    const id = location.pathname.split("/").pop();
    const early = late && !(window.__streamStatuses || []).some((s) => s.status === "running");
    let response = await real(input, init);
    if (early) {
      const body = JSON.parse(await response.text(), (key, value) =>
        value && value.id === id && value.status ? { ...value, status: "idle" } : value,
      );
      response = new Response(JSON.stringify(body), { status: 200, headers: response.headers });
    }
    if (late) await new Promise((done) => setTimeout(done, DELAY));
    return response;
  };
})();
"""


@pytest.fixture(autouse=True, params=[150, 250, 400, 500])
def _stale_list(page: Page, request: pytest.FixtureRequest) -> None:
    page.add_init_script(_STALE_LIST.replace("DELAY", str(request.param)))
