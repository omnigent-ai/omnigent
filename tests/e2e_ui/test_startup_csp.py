"""E2E: the served SPA starts under a Content-Security-Policy that blocks inline scripts.

The React loader in the built ``index.html`` is an external file, so a deployment proxy
that sends ``script-src 'self'`` still gets a working app. Only the cosmetic
``quiet-boot`` script stays inline, and the policy blocks it.
"""

from __future__ import annotations

from playwright.sync_api import ConsoleMessage, Page, Route, expect

from tests.e2e_ui.conftest import fetch_with_retry

_CSP = "script-src 'self'"


def test_app_starts_when_csp_blocks_inline_scripts(page: Page, live_server: str) -> None:
    """The document carries ``script-src 'self'`` and the app still gets past its boot splash."""

    def with_csp(route: Route) -> None:
        response = fetch_with_retry(route)
        # Only these headers: the fetched body is already decoded, so no Content-Encoding.
        headers = {
            "content-type": response.headers["content-type"],
            "content-security-policy": _CSP,
        }
        route.fulfill(response=response, headers=headers)

    blocked_inline: list[str] = []

    def record_blocked(message: ConsoleMessage) -> None:
        if "Refused to execute inline script" in message.text:
            blocked_inline.append(message.text)

    page.on("console", record_blocked)
    page.route(f"{live_server}/", with_csp)
    page.goto(f"{live_server}/")

    expect(page.get_by_test_id("new-chat-landing")).to_be_visible(timeout=30_000)
    expect(page.locator("#boot-loading")).to_have_count(0)
    # The policy was enforced: it blocked the inline quiet-boot script.
    assert blocked_inline
