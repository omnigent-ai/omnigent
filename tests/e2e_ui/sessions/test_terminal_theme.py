"""E2E: the Settings → Appearance terminal-theme picker themes a live terminal
independently of the app theme, and persists.

The terminal-theme control lives on the Settings page (``pages/SettingsPage.tsx``,
``TerminalThemeControl``): three radio cards — Match app / Light / Dark — under a
``role="radiogroup"`` labelled "Terminal theme". Picking a mode writes the choice
to ``localStorage["omnigent:terminal-theme"]`` (absent = "auto" = follow the app).

Unlike the chrome, the terminal is an xterm.js widget whose colors are a JS
``ITheme`` object, so the choice can't ride the ``.dark`` class the app theme
uses. ``TerminalView`` resolves the mode against the app's resolved appearance
(``resolveTerminalIsDark``) and reflects the result on the mounted terminal as
``data-terminal-theme`` ("light"/"dark") — the portable DOM signal here, since
xterm paints to a WebGL canvas (see ``shells/test_new_shell.py`` for why terminal
pixels aren't asserted). ``auto`` follows the app; ``light``/``dark`` pin the
terminal regardless of the app theme.

This is exactly the pair the feature exists for: a light terminal under a dark
app, and a dark terminal under a light app. The shell is user-launched (no LLM
turn) via the tab strip's "+" → Shell menu, mirroring
``shells/test_new_shell.py``.
"""

from __future__ import annotations

import io
import json
import re
import time
from collections.abc import Callable

import pytest
from PIL import Image
from playwright.sync_api import Locator, Page, WebSocket, expect

from tests.e2e_ui._quick_pick_palette import enable_quick_pick_palette, run_palette_command
from tests.e2e_ui.conftest import open_right_rail

TERMINAL_THEME_KEY = "omnigent:terminal-theme"
APP_THEME_KEY = "web-theme"


def _html_has_dark(page: Page) -> bool:
    """True when the ``dark`` class is applied to ``<html>`` (next-themes)."""
    return page.evaluate("() => document.documentElement.classList.contains('dark')")


def _stored_terminal_theme(page: Page) -> str | None:
    """The persisted terminal-theme mode, or None when unset (default "auto")."""
    return page.evaluate(f"() => window.localStorage.getItem('{TERMINAL_THEME_KEY}')")


def _open_appearance(page: Page, base_url: str) -> None:
    """Navigate to the Settings Appearance section and wait for the control."""
    page.goto(f"{base_url}/settings/appearance")
    expect(page.get_by_role("radiogroup", name="Terminal theme")).to_be_visible(timeout=30_000)


def _pick_app_theme(page: Page, mode: str) -> None:
    """Pin the app theme to an explicit mode via its Appearance radio card."""
    card = page.get_by_test_id(f"theme-{mode}")
    card.click()
    expect(card).to_have_attribute("aria-checked", "true")


def _pick_terminal_theme(page: Page, mode: str) -> None:
    """Pick a terminal-theme mode via its Appearance radio card."""
    card = page.get_by_test_id(f"terminal-theme-{mode}")
    card.click()
    expect(card).to_have_attribute("aria-checked", "true")


def _open_new_shell(page: Page) -> None:
    """Create a shell via the tab strip's "+" → Shell menu (mirrors test_new_shell)."""
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("button", name="Open new").click()
    page.get_by_role("menuitem", name=re.compile("Shell")).click()


def _connected_main_terminal(page: Page):
    """Wait for a freshly opened shell's xterm to mount + connect in the rail.

    The shell now opens as a tab in the workspace rail (not the main
    column), so its xterm lives inside the "Workspace" complementary region.
    """
    rail = page.get_by_role("complementary", name="Workspace")
    expect(rail.get_by_role("button", name=re.compile(r"^Close zsh · u-"))).to_be_visible(
        timeout=60_000
    )
    terminal_view = rail.get_by_test_id("terminal-view").last
    expect(terminal_view).to_be_visible(timeout=20_000)
    expect(terminal_view).to_have_attribute("data-state", "connected", timeout=20_000)
    return terminal_view


def test_light_terminal_under_dark_app(page: Page, terminal_session: tuple[str, str]) -> None:
    """A "Light" terminal stays light while the app runs Dark.

    Pins the app to Dark and the terminal to Light in Settings, then launches a
    shell: the mounted terminal resolves to light (``data-terminal-theme=light``)
    even though ``<html>`` carries the ``dark`` class. This is the "light terminal
    with a dark theme" case.
    """
    base_url, session_id = terminal_session

    _open_appearance(page, base_url)
    _pick_app_theme(page, "dark")
    _pick_terminal_theme(page, "light")
    assert _html_has_dark(page), "app should be dark after picking the Dark theme card"
    assert _stored_terminal_theme(page) == "light", "terminal theme choice was not persisted"

    page.goto(f"{base_url}/c/{session_id}")
    _open_new_shell(page)
    terminal_view = _connected_main_terminal(page)

    # The terminal is light despite the dark app chrome — the two themes are
    # independent, which is the whole point of the feature.
    expect(terminal_view).to_have_attribute("data-terminal-theme", "light")
    assert _html_has_dark(page), "app theme must stay dark while the terminal is light"


def test_dark_terminal_under_light_app(page: Page, terminal_session: tuple[str, str]) -> None:
    """A "Dark" terminal stays dark while the app runs Light.

    The mirror of the light-on-dark case: pin the app to Light and the terminal to
    Dark, launch a shell, and confirm the terminal resolves to dark
    (``data-terminal-theme=dark``) with no ``dark`` class on ``<html>``.
    """
    base_url, session_id = terminal_session

    _open_appearance(page, base_url)
    _pick_app_theme(page, "light")
    _pick_terminal_theme(page, "dark")
    assert not _html_has_dark(page), "app should be light after picking the Light theme card"
    assert _stored_terminal_theme(page) == "dark", "terminal theme choice was not persisted"

    page.goto(f"{base_url}/c/{session_id}")
    _open_new_shell(page)
    terminal_view = _connected_main_terminal(page)

    expect(terminal_view).to_have_attribute("data-terminal-theme", "dark")
    assert not _html_has_dark(page), "app theme must stay light while the terminal is dark"


def test_terminal_theme_control_defaults_and_persists(page: Page, live_server: str) -> None:
    """Match-app is the default; a pick persists and survives a reload.

    A fast, shell-free check of the control itself: fresh context selects "Match
    app" with nothing stored; picking Light persists "light" and re-selects after
    a full reload (so the choice a terminal reads at mount is durable).
    """
    base_url = live_server
    _open_appearance(page, base_url)

    # Fresh context → "Match app" (auto) is the selected default, nothing stored.
    expect(page.get_by_test_id("terminal-theme-auto")).to_have_attribute("aria-checked", "true")
    assert _stored_terminal_theme(page) is None, "a fresh load should store no terminal theme"

    _pick_terminal_theme(page, "light")
    assert _stored_terminal_theme(page) == "light"

    page.reload()
    expect(page.get_by_role("radiogroup", name="Terminal theme")).to_be_visible(timeout=30_000)
    expect(page.get_by_test_id("terminal-theme-light")).to_have_attribute("aria-checked", "true")
    assert _stored_terminal_theme(page) == "light", "the terminal theme did not survive a reload"


# A warm custom theme, with a tint for each appearance, as Settings → Appearance saves it.
_CUSTOM_THEME = {
    "basePalette": "omni",
    "accent": "#c2410c",
    "darkAccent": "#fb923c",
    "tint": "#e9dcc3",
    "darkTint": "#1c1914",
    "contrast": 50,
    "translucentSidebar": False,
}


def _theme_background(page: Page) -> tuple[int, int, int]:
    """The theme's background color in the app's appearance, as the browser resolves it."""
    rgb = page.evaluate(
        """() => {
          const probe = document.createElement("div");
          probe.style.backgroundColor = getComputedStyle(document.documentElement)
            .getPropertyValue("--background").trim();
          document.body.append(probe);
          const color = getComputedStyle(probe).backgroundColor;
          probe.remove();
          return color.match(/\\d+/g).slice(0, 3).map(Number);
        }"""
    )
    return (rgb[0], rgb[1], rgb[2])


def _painted(page: Page, x: float, y: float) -> tuple[int, int, int]:
    """The color most of a small square of the screen at (x, y) shows."""
    png = page.screenshot(clip={"x": x, "y": y, "width": 12, "height": 12})
    with Image.open(io.BytesIO(png)) as image:
        rgb = image.convert("RGB")
        colors = rgb.getcolors(rgb.width * rgb.height) or []
    _count, (red, green, blue) = max(colors)
    return (red, green, blue)


def _expect_terminal_background(
    terminal: Locator, expected: Callable[[], tuple[int, int, int]], what: str
) -> None:
    """Both the terminal's padding and xterm's screen show the ``expected()`` background.

    xterm paints on a canvas, so the check reads the screen: an empty corner of xterm's
    screen, and the padding around it.
    """
    page = terminal.page
    screen = terminal.locator(".xterm-screen")
    last: dict[str, object] = {}
    for _ in range(50):
        want = expected()
        screen_box = screen.bounding_box()
        terminal_box = terminal.bounding_box()
        if screen_box is None or terminal_box is None:
            # xterm lays its screen out a moment after the attach connects.
            last = {"want": want, "laid_out": False}
            page.wait_for_timeout(100)
            continue
        last = {
            "want": want,
            "xterm": _painted(
                page,
                screen_box["x"] + screen_box["width"] - 30,
                screen_box["y"] + screen_box["height"] - 30,
            ),
            "padding": _painted(
                page,
                terminal_box["x"] + terminal_box["width"] - 12,
                terminal_box["y"] + terminal_box["height"] - 12,
            ),
        }
        if last["xterm"] == want and last["padding"] == want:
            return
        page.wait_for_timeout(100)
    raise AssertionError(f"the terminal doesn't show {what}: {last}")


def _expect_terminal_on_the_theme_background(terminal: Locator) -> None:
    _expect_terminal_background(
        terminal, lambda: _theme_background(terminal.page), "the theme's background"
    )


def _pick_theme(page: Page, name: str) -> None:
    """Choose a theme from ⌘K's Select theme…, from the chat: a focused shell takes Control+K."""
    page.get_by_placeholder("Send a message…").focus()
    run_palette_command(page, "select theme", "Select theme…")
    theme_input = page.get_by_role("combobox", name="Select theme")
    expect(theme_input).to_be_focused(timeout=10_000)
    theme_input.fill(name)
    page.keyboard.press("Enter")
    expect(theme_input).to_have_count(0)


# The fixed terminal backgrounds each appearance keeps with ``terminal_theme_colors`` off.
_FIXED_BACKGROUNDS = {"light": (255, 255, 255), "dark": (10, 10, 10)}


def _open_terminal_on_a_custom_theme(
    page: Page, base_url: str, session_id: str, appearance: str, *features: str
) -> tuple[Locator, list[WebSocket]]:
    """Open a tabs-sidebar terminal under the custom theme, with ``features`` also reported on.

    Returns the connected terminal and each terminal attach the page opens, the agent's own
    included, to tell a re-theme from a reconnect: xterm draws on a canvas, so the shell's text
    can't be read back from the page.
    """
    enable_quick_pick_palette(page, "workspace_sidebar_v2", *features)
    stored = {
        "omnigent:pinned-workspace-tabs": "[]",
        APP_THEME_KEY: appearance,
        "omnigent:ui-theme-palette": json.dumps("custom"),
        "omnigent:custom-theme": json.dumps(_CUSTOM_THEME),
    }
    page.add_init_script(
        f"for (const [key, value] of Object.entries({json.dumps(stored)})) "
        "window.localStorage.setItem(key, value);"
    )
    attaches: list[WebSocket] = []
    page.on("websocket", lambda socket: "/attach" in socket.url and attaches.append(socket))
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.locator("html")).to_have_attribute("data-theme", "custom", timeout=30_000)
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    expect(sidebar.get_by_role("combobox", name="Open an app in this tab")).to_be_focused(
        timeout=10_000
    )
    sidebar.get_by_role("option", name=re.compile(r"^Terminal", re.IGNORECASE)).click()
    terminal = sidebar.get_by_test_id("terminal-view").last
    expect(terminal).to_have_attribute("data-state", "connected", timeout=60_000)
    expect(terminal).to_have_attribute("data-terminal-theme", appearance)
    return terminal, attaches


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_terminal_keeps_its_fixed_colors_with_terminal_theme_colors_off(
    page: Page, terminal_session: tuple[str, str], appearance: str
) -> None:
    """With ``terminal_theme_colors`` off, a terminal keeps the fixed colors under any theme."""
    base_url, session_id = terminal_session
    terminal, _attaches = _open_terminal_on_a_custom_theme(page, base_url, session_id, appearance)
    fixed = _FIXED_BACKGROUNDS[appearance]
    # The custom theme's own background differs, so the fixed one isn't the theme's by chance.
    assert _theme_background(page) != fixed
    _expect_terminal_background(terminal, lambda: fixed, f"the fixed {appearance} background")

    _pick_theme(page, "nord")
    expect(page.locator("html")).to_have_attribute("data-theme", "nord")
    assert _theme_background(page) != fixed
    _expect_terminal_background(terminal, lambda: fixed, f"the fixed {appearance} background")


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_terminal_follows_a_custom_theme_and_changes_with_it(
    page: Page, terminal_session: tuple[str, str], appearance: str
) -> None:
    """With ``terminal_theme_colors`` on, a terminal takes a custom theme's colors and follows
    a theme change live.

    The terminal keeps Match app, so it takes the theme's colors in the app's appearance. Picking
    another theme from ⌘K re-themes the open terminal without reopening it, and so does picking
    the custom theme again.
    """
    base_url, session_id = terminal_session
    terminal, attaches = _open_terminal_on_a_custom_theme(
        page, base_url, session_id, appearance, "terminal_theme_colors"
    )

    _expect_terminal_on_the_theme_background(terminal)
    shell_attach = f"/terminals/{terminal.get_attribute('data-terminal-id')}/attach"

    def shell_attaches() -> list[WebSocket]:
        return [socket for socket in attaches if shell_attach in socket.url]

    # A shell that connected through the relay may move to the direct route a moment later, a
    # re-dial of its own; the switches start once its attaches have held still for 2 s.
    connected: list[WebSocket] = []
    held_since = time.monotonic()
    deadline = held_since + 30
    while time.monotonic() < deadline:
        current = shell_attaches()
        if current != connected:
            connected, held_since = current, time.monotonic()
        elif connected and not connected[-1].is_closed() and time.monotonic() - held_since >= 2:
            break
        page.wait_for_timeout(200)
    else:
        raise AssertionError(f"the shell's attach never settled: {[s.url for s in connected]}")

    # The open terminal follows a theme change, and the custom theme coming back, on the attach
    # it already had.
    _pick_theme(page, "nord")
    expect(page.locator("html")).to_have_attribute("data-theme", "nord")
    _expect_terminal_on_the_theme_background(terminal)
    _pick_theme(page, "custom")
    expect(page.locator("html")).to_have_attribute("data-theme", "custom")
    _expect_terminal_on_the_theme_background(terminal)
    expect(terminal).to_have_attribute("data-state", "connected")
    # The shell opened no new attach, and the one it uses is still open.
    assert shell_attaches() == connected, [socket.url for socket in shell_attaches()]
    assert not connected[-1].is_closed(), "the shell's attach closed during the theme changes"
