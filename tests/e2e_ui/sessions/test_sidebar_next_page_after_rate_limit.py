"""The sidebar's next page of sessions comes back on its own after a rate limit lifts.

Scrolling the session list loads its next page. When that request was refused
with HTTP 429, the sidebar said "Some sessions could not be loaded." and kept
saying it after the limit lifted, until someone clicked Retry: the page-wide
recovery that re-reads failed panels didn't cover the list's next page. This
refuses only the list's next-page requests with the platform's 429
(``Retry-After: 1``) while the sidebar scrolls, lifts the limit, and requires
the next page to load and the error to clear with no click.
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import Page, Response, Route, expect

_EXTRA_SESSIONS = 35  # more than one sidebar page (30 rows)
_PLATFORM_BODY = json.dumps(
    {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Exceeded the rate limit. Retry later."}
)
_ERROR = "Some sessions could not be loaded."


def _is_next_page(url: str) -> bool:
    parts = urlsplit(url)
    return parts.path.endswith("/v1/sessions") and "after" in parse_qs(parts.query)


def test_sidebar_next_page_returns_after_rate_limit_lifts(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    base_url, session_id = seeded_session
    agent_id = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json()["agent_id"]
    created: list[str] = []
    try:
        for index in range(_EXTRA_SESSIONS):
            resp = httpx.post(
                f"{base_url}/v1/sessions",
                json={"agent_id": agent_id, "initial_items": [], "title": f"paged-{index:02d}"},
                timeout=30.0,
            )
            resp.raise_for_status()
            body = resp.json()
            created.append(body.get("id") or body["session_id"])

        limited = {"on": False}
        refused: list[str] = []
        loaded_after_lift: list[str] = []

        def refuse_next_page(route: Route) -> None:
            if (
                limited["on"]
                and route.request.method == "GET"
                and _is_next_page(route.request.url)
            ):
                refused.append(route.request.url)
                route.fulfill(
                    status=429,
                    headers={"Retry-After": "1"},
                    content_type="application/json",
                    body=_PLATFORM_BODY,
                )
                return
            route.fallback()

        def note_page(response: Response) -> None:
            if not limited["on"] and refused and _is_next_page(response.url) and response.ok:
                loaded_after_lift.append(response.url)

        page.route(re.compile(r"/v1/sessions\?"), refuse_next_page)
        page.on("response", note_page)
        page.set_viewport_size({"width": 1280, "height": 860})
        page.goto(f"{base_url}/")
        expect(page.locator('a[href*="/c/"]').first).to_be_visible(timeout=60_000)

        # Scroll the session list while its next page is refused.
        limited["on"] = True
        error = page.get_by_text(_ERROR)
        deadline = time.monotonic() + 60
        while error.count() == 0:
            assert time.monotonic() < deadline, "the sidebar never asked for its next page"
            page.mouse.move(150, 600)
            page.mouse.wheel(0, 4000)
            page.wait_for_timeout(400)
        assert refused, "the next page was never refused"

        # The limit holds a little longer, then lifts; nothing is clicked.
        page.wait_for_timeout(5_000)
        limited["on"] = False
        deadline = time.monotonic() + 30
        while not loaded_after_lift:
            assert time.monotonic() < deadline, "the sidebar never loaded its next page again"
            page.wait_for_timeout(250)
        expect(error, "the sidebar still says it couldn't load sessions").to_have_count(
            0, timeout=10_000
        )
    finally:
        for created_id in created:
            httpx.delete(f"{base_url}/v1/sessions/{created_id}", timeout=10.0)
