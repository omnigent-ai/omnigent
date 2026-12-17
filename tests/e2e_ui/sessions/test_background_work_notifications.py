"""E2E: with "Wait for background work before notifying" on, a turn that ends during
background work notifies and reads unread only once that work ends. The test posts the
background-work reports a native runner sends."""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import configure_mock_llm
from tests.e2e_ui.sessions._sidebar_helpers import sidebar_row, unread_dot
from tests.e2e_ui.sessions.test_idle_notifications import (
    _HARNESS_INIT_SCRIPT,
    _reset_session_status_probe,
    _wait_for_observed_session_status,
)

_TOGGLE = "hold-notifications-for-background-work-toggle"
_PROMPT = "Reply with a one-sentence greeting. (background-work-hold)"
_TITLES_OFF = "localStorage.setItem('omnigent:background-session-titles', 'off')"
_VIEWPORT = {"width": 1280, "height": 720}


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


@pytest.mark.browser_context_args(viewport=_VIEWPORT)
def test_turn_end_waits_for_background_work(
    request: pytest.FixtureRequest,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    """A turn that ends with background work running notifies only once that work ends."""
    base_url, session_id = seeded_session
    # The reply waits on the mock's gate so the turn can't end before the test leaves it.
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "Hello there.", "block": True}],
        match="background-work-hold",
    )
    _report_background_work(base_url, session_id, True)
    page: Page = request.getfixturevalue("page")
    page.add_init_script(_HARNESS_INIT_SCRIPT)
    page.add_init_script(_TITLES_OFF)

    toggle = _open_general_settings(page, base_url)
    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "true")

    page.goto(f"{base_url}/c/{session_id}")
    page.mouse.click(5, 5)
    row = sidebar_row(page, session_id)
    background_icon = row.get_by_role("img", name="Working in the background")
    expect(background_icon).to_be_visible(timeout=30_000)

    _reset_session_status_probe(page)
    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible()
    composer.fill(_PROMPT)
    page.get_by_role("button", name="Send", exact=True).click()
    try:
        _wait_for_observed_session_status(page, session_id, "running", timeout=30_000)
        poll_until(
            lambda: httpx.get(f"{mock_llm_server_url}/gate/pending", timeout=5.0).json()[
                "pending"
            ],
            timeout_s=30.0,
            interval_s=0.25,
        )
        # Leave the session so its turn end is eligible to notify.
        page.get_by_test_id("new-chat-button").click()
        page.wait_for_url(lambda url: f"/c/{session_id}" not in url, timeout=10_000)
        # Landing the reply in the same wall-clock second as this departure would
        # anchor the read baseline at the reply's updated_at, so no dot could ever
        # show; let the second tick over before releasing it.
        page.wait_for_timeout(1_200)
    finally:
        httpx.post(f"{mock_llm_server_url}/gate/release", timeout=5.0)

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
    # A duplicate notification would land in this window.
    page.wait_for_timeout(3_000)  # custom-lint: disable=sleep-then-assert -- duplicate window
    notifs = page.evaluate("window.__notifs")
    assert len(notifs) == 1, notifs
    assert notifs[0]["options"]["tag"] == f"omnigent:session:{session_id}", notifs
