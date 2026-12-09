"""Dark mode must not paint a light page before the app's script applies the theme."""

from __future__ import annotations

import re

from playwright.sync_api import Page, expect

from tests.browser_ui.conftest import BrowserContract

_APP_ENTRY = re.compile(r"/assets/index-[^/]+\.js$")


def _luminance(rgb: str) -> float:
    red, green, blue = (int(channel) for channel in re.findall(r"\d+", rgb)[:3])
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def test_dark_mode_page_background_is_dark_before_the_app_script_runs(
    page: Page, browser_contract: BrowserContract
) -> None:
    # Holding the entry bundle back keeps the page in the state a slow cold start paints first.
    browser_contract.route(_APP_ENTRY, lambda route: route.abort())
    page.set_viewport_size({"width": 393, "height": 659})
    page.emulate_media(color_scheme="dark")
    page.goto(browser_contract.base_url + "/")
    expect(page.locator("#boot-loading")).to_be_visible()
    assert not page.evaluate("() => document.documentElement.classList.contains('dark')")

    html, body, splash = page.evaluate(
        """() => [document.documentElement, document.body, document.getElementById('boot-loading')]
          .map(element => getComputedStyle(element).backgroundColor)"""
    )
    assert _luminance(splash) <= 128, f"boot splash background is light: {splash}"
    assert html == body == splash, f"pre-script html {html} and body {body} differ from the splash"
