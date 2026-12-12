"""An extension's sidebar entry shows up even when its first catalog read was rate limited.

The app reads the extension catalog once per page. When that read was refused with
HTTP 429, the page treated the refusal as "no extensions" and never read the
catalog again: installed extensions' pages and sidebar entries stayed missing until
a reload. This refuses the page's first catalog read with the platform's 429
(``Retry-After: 1``), answers later reads with a one-extension catalog, and requires
the extension's sidebar entry to appear with no reload.
"""

from __future__ import annotations

import json
import time

from playwright.sync_api import Page, Route, expect

_PLATFORM_BODY = json.dumps(
    {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Exceeded the rate limit. Retry later."}
)
_CATALOG = json.dumps(
    {
        "object": "list",
        "data": [
            {
                "object": "extension",
                "id": "example.hello",
                "display_name": "Hello Extension",
                "distribution": "omnigent-hello-extension",
                "version": "0.1.0",
                "extension_api": 1,
                "status": "enabled",
                "permissions": [],
                "pages": [
                    {"id": "hello", "title": "Hello Extension", "route": "hello", "view": "hello"}
                ],
                "primary_navigation": [
                    {
                        "id": "hello-nav",
                        "label": "Hello Extension",
                        "page": "hello",
                        "icon": "puzzle",
                        "order": 0,
                        "when": None,
                    }
                ],
                "browser": {
                    "declared": False,
                    "has_styles": False,
                    "digest": None,
                    "script_url": None,
                    "style_url": None,
                },
            }
        ],
    }
)


def test_extension_nav_appears_after_a_rate_limited_catalog_read(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    base_url, _ = seeded_session
    reads: list[int] = []

    def extension_catalog(route: Route) -> None:
        if route.request.method != "GET":
            route.fallback()
            return
        reads.append(429 if not reads else 200)
        if reads[-1] == 429:
            route.fulfill(
                status=429,
                headers={"Retry-After": "1"},
                content_type="application/json",
                body=_PLATFORM_BODY,
            )
            return
        route.fulfill(status=200, content_type="application/json", body=_CATALOG)

    page.route("**/v1/extensions", extension_catalog)
    page.goto(f"{base_url}/")
    expect(page.get_by_role("link", name="Automations")).to_be_visible(timeout=60_000)
    deadline = time.monotonic() + 30
    while not reads:
        assert time.monotonic() < deadline, "the page never read the extension catalog"
        page.wait_for_timeout(200)
    assert reads[0] == 429

    # No reload: the page has to read the catalog again on its own once the limit allows.
    expect(
        page.get_by_test_id("extension-nav-hello-nav"),
        "the extension's sidebar entry never appeared after the rate-limited read",
    ).to_be_visible(timeout=20_000)
