"""E2E: a new session the rate limiter refuses (HTTP 429) is created on its own once it lifts.

From the new-session page, the user types a task and presses Send. A rate
limiter answers ``POST /v1/sessions`` with 429 before the server sees it, so no
session exists and creating it again can't duplicate one. The page should wait
out the limit with a calm "Rate limited, retrying in …" and create the session
on its own, with no second click. When the limit outlasts its retries, it gives
up calmly with a "not created" notice and keeps the user's text.

The limiter's answer is the platform proxy's shape: ``Retry-After: 1`` and an
``error_code`` body for the retry case, and no ``Retry-After`` for the give-up.
Hosts, agents and the create's success are the start-session harness's stubs
(the headless harness registers no host), as in ``test_start_session.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from playwright.async_api import Page, Route, async_playwright
from playwright.async_api import expect as expect_async

from tests._helpers.polling import poll_until_async
from tests.e2e_ui.start_session.test_start_session import (
    _HOST_ID,
    _SESSIONS_RE,
    _register_common_routes,
    _run_in_fresh_loop,
)

_PLATFORM_LIMIT_BODY = {
    "error_code": "REQUEST_LIMIT_EXCEEDED",
    "message": "Too many requests.",
}
# The client's longest give-up: four jittered backoffs (at most 1.5 + 3 + 6 + 12 s).
_GIVE_UP_MS = 45_000


async def _soft(failures: list[str], label: str, check: Callable[[], Awaitable[None]]) -> None:
    """Run one check and record its failure, so each symptom is reported on its own."""
    try:
        await check()
    except AssertionError as exc:
        failures.append(f"{label}: {exc}")


async def _open_landing(page: Page, base_url: str, session_id: str) -> list[dict[str, Any]]:
    """Open the new-session page on the harness's stubbed host and agent.

    :returns: Bodies of the creates that got through to the (stubbed) server.
    """
    created: list[dict[str, Any]] = []
    await _register_common_routes(page, created_session_id=session_id, create_bodies=created)

    async def hide_other_agents(route: Route) -> None:
        await route.fulfill(
            status=200, content_type="application/json", body=json.dumps({"data": []})
        )

    await page.route(
        re.compile(r"/v1/sessions\?(?!.*pinned=).*visibility=mine"), hide_other_agents
    )
    # A recent working directory for the stubbed host, so only the text gates Send.
    await page.add_init_script(
        f"""window.localStorage.setItem(
            "omnigent:recent-workspaces",
            JSON.stringify({{ {_HOST_ID}: ["/work/repo"] }})
        );"""
    )
    return created


async def _throttle_creates(
    page: Page, headers: dict[str, str], refusals: int | None
) -> list[str]:
    """Answer the first ``refusals`` creates with the platform's 429 (all if None).

    Registered after the harness's routes, so it sees each create first and hands
    the rest to the harness's create stub.

    :returns: The text of each refused create's body.
    """
    refused: list[str] = []

    async def limit(route: Route) -> None:
        if route.request.method != "POST" or (refusals is not None and len(refused) >= refusals):
            await route.fallback()
            return
        refused.append(route.request.post_data or "")
        await route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **headers},
            body=json.dumps(_PLATFORM_LIMIT_BODY),
        )

    await page.route(_SESSIONS_RE, limit)
    return refused


def test_rate_limited_create_retries_on_its_own(seeded_session: tuple[str, str]) -> None:
    """Two creates refused, then the limit lifts: the session is created with no click."""
    _run_in_fresh_loop(_drive_retry(*seeded_session))


async def _drive_retry(base_url: str, session_id: str) -> None:
    prompt = "rate-limited-create-sentinel summarize the open incidents"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        try:
            created = await _open_landing(page, base_url, session_id)
            refused = await _throttle_creates(page, {"Retry-After": "1"}, refusals=2)
            await page.goto(f"{base_url}/")
            composer = page.get_by_test_id("new-chat-landing-input")
            await composer.wait_for(state="visible", timeout=30_000)
            await composer.fill(prompt)
            await page.get_by_test_id("new-chat-landing-submit").click()

            failures: list[str] = []
            await _soft(
                failures,
                "the page counts down to its retry",
                lambda: expect_async(
                    page.get_by_text(re.compile(r"Rate limited, retrying")).first
                ).to_be_visible(timeout=10_000),
            )
            try:
                await poll_until_async(lambda: len(created) == 1, timeout_s=30.0)
            except AssertionError:
                failures.append(
                    f"the session was created with no click: {len(created)} creates got through"
                )
            if len(refused) != 2:
                failures.append(f"the limiter refused two creates: saw {len(refused)}")
            if len(created) > 1:
                failures.append(f"exactly one create got through: saw {len(created)}")
            await _soft(
                failures,
                "the page opens the created session",
                lambda: expect_async(page).to_have_url(
                    re.compile(rf"/c/{session_id}"), timeout=30_000
                ),
            )
            await _soft(
                failures,
                "no raw rate-limit text",
                lambda: expect_async(page.get_by_text("Too many requests.")).to_have_count(0),
            )
            assert not failures, "rate-limited create:\n" + "\n".join(failures)
        finally:
            await page.context.close()
            await browser.close()


def test_rate_limited_create_gives_up_calmly(seeded_session: tuple[str, str]) -> None:
    """Every create refused: a few retries, then a calm "not created" notice; the text stays."""
    _run_in_fresh_loop(_drive_give_up(*seeded_session))


async def _drive_give_up(base_url: str, session_id: str) -> None:
    prompt = "rate-limited-create-give-up-sentinel draft the release notes"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        try:
            created = await _open_landing(page, base_url, session_id)
            refused = await _throttle_creates(page, {}, refusals=None)
            await page.goto(f"{base_url}/")
            composer = page.get_by_test_id("new-chat-landing-input")
            await composer.wait_for(state="visible", timeout=30_000)
            await composer.fill(prompt)
            await page.get_by_test_id("new-chat-landing-submit").click()

            notice = page.get_by_text(re.compile(r"not created", re.IGNORECASE)).first
            failures: list[str] = []
            await _soft(
                failures,
                "a calm notice says the session wasn't created",
                lambda: expect_async(notice).to_be_visible(timeout=_GIVE_UP_MS),
            )
            await _soft(
                failures,
                "the notice names the rate limit",
                lambda: expect_async(notice).to_have_text(
                    re.compile(r"rate limit", re.IGNORECASE)
                ),
            )
            if not 2 <= len(refused) <= 5:
                failures.append(
                    f"it retried on its own, a bounded number of times: {len(refused)} creates"
                )
            if created:
                failures.append(f"no create got through: saw {len(created)}")
            landing = page.get_by_test_id("new-chat-landing-input")
            await _soft(
                failures,
                "the user's text is kept on the new-session page",
                lambda: expect_async(landing).to_have_value(prompt, timeout=10_000),
            )
            assert not failures, "rate-limited create:\n" + "\n".join(failures)
        finally:
            await page.context.close()
            await browser.close()
