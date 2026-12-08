"""Dark mode must not paint a light page before the app's script applies the theme."""

from __future__ import annotations

import re

from playwright.sync_api import Page, expect

from tests.browser_ui.conftest import BrowserContract

_APP_ENTRY = re.compile(r"/assets/index-[^/]+\.js$")


def _luminance(rgb: str) -> float:
    red, green, blue = (int(channel) for channel in re.findall(r"\d+", rgb)[:3])
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _canvas_background(page: Page) -> str:
    """The color the document paints wherever the boot splash is not drawn yet."""
    styles = page.evaluate(
        """() => ({
          html: getComputedStyle(document.documentElement).backgroundColor,
          body: getComputedStyle(document.body).backgroundColor,
          scheme: getComputedStyle(document.documentElement).colorScheme,
        })"""
    )
    for color in (styles["html"], styles["body"]):
        if color not in ("transparent", "rgba(0, 0, 0, 0)"):
            return color
    return "rgb(0, 0, 0)" if "dark" in styles["scheme"] else "rgb(255, 255, 255)"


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

    background = _canvas_background(page)
    assert _luminance(background) <= 128, f"pre-script page background is light: {background}"
