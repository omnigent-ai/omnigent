"""E2E: with "Wait for background work before notifying" on, a turn that ends during
background work notifies and reads unread only once that work ends. The test posts the
background-work reports a native runner sends; a banner shows each stubbed notification."""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.sessions._sidebar_helpers import sidebar_row, unread_dot
from tests.e2e_ui.sessions.test_idle_notifications import (
    _HARNESS_INIT_SCRIPT,
    _reset_session_status_probe,
    _send_prompt,
    _wait_for_observed_session_status,
)

_TOGGLE = "hold-notifications-for-background-work-toggle"
_VIEWPORT = {"width": 1280, "height": 720}

# Shows each stubbed notification on the page so the recording can show it.
_NOTIFICATION_BANNER_SCRIPT = """
(() => {
  const Recorded = window.Notification;
  class BannerNotification extends Recorded {
    constructor(title, options) {
      super(title, options);
      const show = () => {
        const banner = document.createElement("div");
        banner.setAttribute("data-testid", "stub-notification-banner");
        banner.style.cssText =
          "position:fixed;top:12px;right:12px;z-index:2147483647;max-width:360px;" +
          "padding:10px 14px;border-radius:8px;background:#1f2937;color:#fff;" +
          "font:13px/1.4 sans-serif;box-shadow:0 4px 16px rgba(0,0,0,.3)";
        banner.textContent = "Notification: " + title;
        document.body.appendChild(banner);
      };
      if (document.body) show(); else window.addEventListener("DOMContentLoaded", show);
    }
  }
  window.Notification = BannerNotification;
})();
"""


def _report_background_work(base_url: str, session_id: str, running: bool) -> None:
    """Post the background-work report a native runner sends for *session_id*."""
    response = httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={"type": "external_background_work", "data": {"running": running}},
        timeout=10.0,
    )
    response.raise_for_status()


def _open_general_settings(page: Page, base_url: str):
    """Open Settings → General and return the setting's switch."""
    page.goto(f"{base_url}/settings/general")
    toggle = page.get_by_test_id(_TOGGLE)
    expect(toggle).to_be_visible(timeout=30_000)
    return toggle


@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_wait_for_background_work_defaults_off_and_persists(
    request: pytest.FixtureRequest,
    live_server: str,
) -> None:
    """The setting starts off, survives a reload once on, and turns back off."""
    page: Page = request.getfixturevalue("page")
    toggle = _open_general_settings(page, live_server)
    expect(page.get_by_test_id("settings-group-notifications")).to_contain_text(
        "Approvals and questions still notify"
    )
    expect(toggle).to_have_attribute("aria-checked", "false")
    # Brief pauses keep each state on screen long enough to follow in a recording.
    page.wait_for_timeout(2_000)

    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "true")
    page.wait_for_timeout(1_500)

    page.reload()
    toggle = page.get_by_test_id(_TOGGLE)
    expect(toggle).to_have_attribute("aria-checked", "true", timeout=30_000)
    page.wait_for_timeout(1_500)

    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "false")
    page.reload()
    expect(page.get_by_test_id(_TOGGLE)).to_have_attribute("aria-checked", "false", timeout=30_000)
    page.wait_for_timeout(1_500)


@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_turn_end_waits_for_background_work(
    request: pytest.FixtureRequest,
    seeded_session: tuple[str, str],
) -> None:
    """A turn that ends with background work running notifies only once that work ends."""
    base_url, session_id = seeded_session
    _report_background_work(base_url, session_id, True)
    page: Page = request.getfixturevalue("page")
    page.add_init_script(_HARNESS_INIT_SCRIPT)
    page.add_init_script(_NOTIFICATION_BANNER_SCRIPT)

    toggle = _open_general_settings(page, base_url)
    page.wait_for_timeout(1_500)
    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "true")
    page.wait_for_timeout(1_000)

    page.goto(f"{base_url}/c/{session_id}")
    page.mouse.click(5, 5)
    row = sidebar_row(page, session_id)
    background_icon = row.get_by_role("img", name="Working in the background")
    expect(background_icon).to_be_visible(timeout=30_000)
    page.wait_for_timeout(1_500)

    _reset_session_status_probe(page)
    _send_prompt(page)
    _wait_for_observed_session_status(page, session_id, "running", timeout=30_000)
    # Leave the session so its turn end is eligible to notify.
    page.get_by_test_id("new-chat-button").click()
    page.wait_for_url(lambda url: f"/c/{session_id}" not in url, timeout=10_000)

    _wait_for_observed_session_status(page, session_id, "idle", timeout=90_000)
    expect(background_icon).to_be_visible(timeout=30_000)
    row.scroll_into_view_if_needed()
    expect(row).to_be_in_viewport()
    # Past the 10s settle window a turn end would otherwise have notified.
    page.wait_for_timeout(13_000)
    assert page.evaluate("window.__notifs") == []
    expect(unread_dot(row)).to_have_count(0)
    expect(background_icon).to_be_visible()

    _report_background_work(base_url, session_id, False)
    expect(unread_dot(row)).to_be_visible(timeout=60_000)
    expect(unread_dot(row)).to_be_in_viewport()
    expect(background_icon).to_have_count(0)
    page.wait_for_function("window.__notifs.length > 0", timeout=30_000)
    expect(page.get_by_test_id("stub-notification-banner")).to_be_visible()
    # A duplicate notification would land in this window.
    page.wait_for_timeout(3_000)  # custom-lint: disable=sleep-then-assert -- duplicate window
    notifs = page.evaluate("window.__notifs")
    assert len(notifs) == 1, notifs
    assert notifs[0]["options"]["tag"] == f"omnigent:session:{session_id}", notifs
