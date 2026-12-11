"""E2E: the account's automatic approval default in Settings and the composer.

Settings saves the default on the real server. The composer then reads it and
starts Claude Code in Auto and Codex in Approve for me; choosing Manual sends an
explicit opt-out. Host, agent catalog and create are stubbed as in the other
composer tests, so the test checks the create request the browser sends.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator

import httpx
import pytest
from playwright.async_api import Page, async_playwright, expect

from tests._helpers.async_thread import run_in_fresh_loop
from tests._helpers.polling import poll_until_async
from tests.e2e_ui.start_session.helpers import select_landing_agent
from tests.e2e_ui.start_session.test_start_session import (
    _HOST_ID,
    _agents_body,
    _codex_native_agents_body,
    _register_common_routes,
)

_SETTING_ROUTE = "/v1/settings/automatic-approval"
_CLAUDE_AUTO_ARGS = ["--permission-mode", "auto"]


def _save_setting(base_url: str, enabled: bool) -> None:
    httpx.put(
        f"{base_url}{_SETTING_ROUTE}", json={"enabled": enabled}, timeout=10.0
    ).raise_for_status()


@pytest.fixture
def automatic_approval_off(live_server: str) -> Iterator[None]:
    """Start and leave the shared server with the default off."""
    _save_setting(live_server, False)
    yield
    _save_setting(live_server, False)


async def _expect_mode(page: Page, label: str) -> None:
    """The permission chip names *label*, in its visible text too."""
    chip = page.get_by_test_id("new-chat-landing-permission-chip")
    await expect(chip).to_have_accessible_name(f"Permission mode: {label}", timeout=30_000)
    await expect(chip).to_contain_text(label)


async def _hold_for_recording(page: Page, milliseconds: int) -> None:
    """Keep a step on screen long enough to read in a recorded run."""
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        await page.wait_for_timeout(milliseconds)


def test_settings_toggle_persists(live_server: str, automatic_approval_off: None) -> None:
    """CUJ-1: turning the default on in Settings survives a reload."""
    run_in_fresh_loop(_drive_settings(live_server))


async def _drive_settings(base_url: str) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page()
        try:
            await page.goto(f"{base_url}/settings/general")
            toggle = page.get_by_test_id("automatic-approval-default-toggle")
            await expect(toggle).to_be_enabled(timeout=30_000)
            await toggle.scroll_into_view_if_needed()
            await expect(toggle).not_to_be_checked()
            await expect(page.get_by_text("Automatic approval for new sessions")).to_be_visible()
            await _hold_for_recording(page, 3_000)

            async with page.expect_response(
                lambda response: (
                    response.url.endswith(_SETTING_ROUTE) and response.request.method == "PUT"
                )
            ) as saved:
                await toggle.click()
            assert (await saved.value).ok
            await expect(toggle).to_be_checked()
            await _hold_for_recording(page, 3_000)

            await page.reload()
            toggle = page.get_by_test_id("automatic-approval-default-toggle")
            await expect(toggle).to_be_enabled(timeout=30_000)
            await toggle.scroll_into_view_if_needed()
            await expect(toggle).to_be_checked()
            await _hold_for_recording(page, 3_000)
        finally:
            await page.context.close()
            await browser.close()
    assert httpx.get(f"{base_url}{_SETTING_ROUTE}", timeout=10.0).json() == {"enabled": True}


def test_composer_starts_in_automatic_review(
    seeded_session: tuple[str, str], automatic_approval_off: None
) -> None:
    """CUJ-2: the composer preselects each harness's automatic mode; Manual opts out."""
    base_url, session_id = seeded_session
    _save_setting(base_url, True)
    run_in_fresh_loop(_drive_composer(base_url, session_id))


async def _drive_composer(base_url: str, session_id: str) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page()
        try:
            bodies: list[dict] = []
            agents = (
                json.loads(_agents_body())["data"]
                + json.loads(_codex_native_agents_body())["data"]
            )
            await _register_common_routes(
                page,
                created_session_id=session_id,
                create_bodies=bodies,
                agents_body=json.dumps({"data": agents}),
            )
            await page.route(
                re.compile(r"/v1/sessions\?.*kind=any"),
                lambda route: route.fulfill(json={"data": []}),
            )
            await page.add_init_script(
                "localStorage.setItem('omnigent:recent-workspaces', "
                f"JSON.stringify({{{_HOST_ID}: ['/work/repo']}}))"
            )
            chip = page.get_by_test_id("new-chat-landing-permission-chip")
            await page.goto(base_url)
            await select_landing_agent(page, "ag_claude_e2e")
            await _expect_mode(page, "Auto")
            await _hold_for_recording(page, 3_000)

            await select_landing_agent(page, "ag_codex_e2e")
            await _expect_mode(page, "Approve for me")
            await _hold_for_recording(page, 3_000)

            await select_landing_agent(page, "ag_claude_e2e")
            await _expect_mode(page, "Auto")
            await page.get_by_test_id("new-chat-landing-input").fill("Fix the flaky login test")
            await _hold_for_recording(page, 3_000)
            await _submit(page)
            await poll_until_async(lambda: len(bodies) == 1)
            assert bodies[0]["terminal_launch_args"] == _CLAUDE_AUTO_ARGS
            assert "automatic_approval" not in bodies[0]
            await expect(page).to_have_url(re.compile(f"/c/{session_id}"), timeout=30_000)
            await _hold_for_recording(page, 3_000)

            await page.goto(base_url)
            await select_landing_agent(page, "ag_claude_e2e")
            await _expect_mode(page, "Auto")
            await _hold_for_recording(page, 3_000)
            await chip.click()
            await page.get_by_test_id("new-chat-landing-permission-option-default").click()
            await _expect_mode(page, "Manual")
            await page.get_by_test_id("new-chat-landing-input").fill("Review the migration plan")
            await _hold_for_recording(page, 3_000)
            await _submit(page)
            await poll_until_async(lambda: len(bodies) == 2)
            assert bodies[1].get("terminal_launch_args") is None
            assert bodies[1]["automatic_approval"] is False
            await expect(page).to_have_url(re.compile(f"/c/{session_id}"), timeout=30_000)
            await _hold_for_recording(page, 3_000)
        finally:
            await page.context.close()
            await browser.close()


async def _submit(page: Page) -> None:
    async with page.expect_request(
        lambda request: request.method == "POST" and request.url.endswith("/v1/sessions")
    ):
        await page.get_by_test_id("new-chat-landing-submit").click()
