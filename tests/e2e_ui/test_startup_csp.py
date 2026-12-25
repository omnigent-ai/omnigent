"""E2E: the served SPA starts under a Content-Security-Policy that blocks inline scripts.

The React loader in the built ``index.html`` is an external file, so a deployment proxy
that sends ``script-src 'self'`` still gets a working app. Only the cosmetic
``quiet-boot`` script stays inline, and the policy blocks it.
"""

from __future__ import annotations

from playwright.sync_api import Page, Route, expect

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

    # Init scripts run before the page's own scripts and aren't subject to its CSP.
    page.add_init_script("""
      window.__startupInlineBlocks = [];
      document.addEventListener('securitypolicyviolation', (event) => {
        if (event.blockedURI !== 'inline') return;
        window.__startupInlineBlocks.push(event.effectiveDirective);
      });
    """)
    page.route(f"{live_server}/", with_csp)
    page.goto(f"{live_server}/")

    expect(page.get_by_test_id("new-chat-landing")).to_be_visible(timeout=30_000)
    expect(page.locator("#boot-loading")).to_have_count(0)
    # The policy was enforced: it blocked the inline quiet-boot script.
    blocked_inline: list[str] = page.evaluate("window.__startupInlineBlocks")
    assert any(directive.startswith("script-src") for directive in blocked_inline), blocked_inline
