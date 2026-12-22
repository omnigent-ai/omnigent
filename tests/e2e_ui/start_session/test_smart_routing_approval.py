"""E2E: Smart Routing's approval choice on the new-chat landing screen.

Smart Routing starts the routed CLI in its automatic-review mode, so the
composer shows Auto review in the permission slot and sends nothing for it.
Picking Manual sends ``automatic_approval: false`` and is remembered for the
next session. Host, agent catalog, info and create are stubbed as in
``test_smart_routing.py``, whose route helpers this file reuses, so the test
checks the create request the browser sends.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from playwright.async_api import Page, Route, async_playwright, expect

from tests._helpers.polling import poll_until_async
from tests.e2e_ui.start_session.test_smart_routing import _register_routing_routes
from tests.e2e_ui.start_session.test_start_session import _run_in_fresh_loop

_INFO_BODY = json.dumps(
    {
        "accounts_enabled": False,
        "single_user": True,
        "needs_setup": False,
        "smart_routing_enabled": True,
        "smart_routing_sources": {"external": True, "oss": False},
        "smart_routing_automatic_approval": True,
    }
)


async def _hold_for_recording(page: Page, milliseconds: int) -> None:
    """Keep a step on screen long enough to read in a recorded run."""
    if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
        await page.wait_for_timeout(milliseconds)


async def _start_smart_routing(page: Page, base_url: str) -> None:
    """Open the landing screen and pick the Smart Routing harness row."""
    await page.goto(f"{base_url}/")
    await page.get_by_test_id("new-chat-landing-input").wait_for(state="visible", timeout=30_000)
    await page.get_by_test_id("new-chat-landing-agent-select").click()
    await page.get_by_test_id("new-chat-landing-harness-smart-routing").click()
    await expect(page.get_by_test_id("new-chat-landing-agent-select")).to_contain_text(
        "Smart Routing"
    )


async def _expect_approval(page: Page, label: str) -> None:
    """The permission chip names *label*."""
    chip = page.get_by_test_id("new-chat-landing-permission-chip")
    await expect(chip).to_have_accessible_name(f"Permission mode: {label}", timeout=30_000)


async def _send(page: Page, message: str) -> None:
    await page.get_by_test_id("new-chat-landing-input").fill(message)
    await page.get_by_test_id("new-chat-landing-submit").click()


def test_smart_routing_starts_in_auto_review_and_remembers_manual(
    seeded_session: tuple[str, str],
) -> None:
    """Auto review sends nothing; a remembered Manual opts every later session out."""
    base_url, session_id = seeded_session
    _run_in_fresh_loop(_drive(base_url, session_id))


async def _drive(base_url: str, session_id: str) -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        try:
            create_bodies: list[dict[str, Any]] = []
            await _register_routing_routes(
                page, created_session_id=session_id, create_bodies=create_bodies
            )

            async def handle_info(route: Route) -> None:
                await route.fulfill(status=200, content_type="application/json", body=_INFO_BODY)

            # Registered last, so it answers before the shared helper's info stub.
            await page.route("**/v1/info", handle_info)

            await _start_smart_routing(page, base_url)
            await _expect_approval(page, "Auto review")
            await _hold_for_recording(page, 3_000)
            await _send(page, "Fix the flaky login test")
            await poll_until_async(lambda: len(create_bodies) == 1)
            assert create_bodies[0]["harness_override"] == "auto", create_bodies[0]
            assert "automatic_approval" not in create_bodies[0], create_bodies[0]
            assert create_bodies[0].get("terminal_launch_args") is None, create_bodies[0]
            await expect(page).to_have_url(re.compile(f"/c/{session_id}"), timeout=30_000)

            await _start_smart_routing(page, base_url)
            await page.get_by_test_id("new-chat-landing-permission-chip").click()
            await page.get_by_test_id("new-chat-landing-permission-option-manual").click()
            await _expect_approval(page, "Manual")
            await _hold_for_recording(page, 3_000)
            await _send(page, "Review the migration plan")
            await poll_until_async(lambda: len(create_bodies) == 2)
            assert create_bodies[1]["harness_override"] == "auto", create_bodies[1]
            assert create_bodies[1]["automatic_approval"] is False, create_bodies[1]
            await expect(page).to_have_url(re.compile(f"/c/{session_id}"), timeout=30_000)

            # The pick survives a fresh landing visit.
            await _start_smart_routing(page, base_url)
            await _expect_approval(page, "Manual")
            await _hold_for_recording(page, 3_000)
        finally:
            await browser.close()
