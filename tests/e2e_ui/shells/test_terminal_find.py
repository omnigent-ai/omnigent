"""E2E: ⌘F in a focused terminal finds text in its output.

A terminal's output is drawn on a canvas, so neither the browser's find nor the
desktop app's find bar can see it. ⌘F with focus in a terminal opens that
terminal's own find bar instead: it searches the scrollback newest match first,
Enter and Shift+Enter step through the matches, and Esc closes the bar, clears
the highlights and hands the keyboard back to the shell.

The page reports a macOS platform so ⌘F is the find chord; elsewhere Ctrl+F
stays the shell's.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.conftest import open_right_rail

_MAC = """
Object.defineProperty(navigator, "platform", { value: "MacIntel" });
Object.defineProperty(navigator, "userAgentData", { value: { platform: "macOS" } });
"""
# The quotes keep the typed command itself from matching; only the output does.
_PRINT_NEEDLES = 'for i in 1 2 3; do echo "needle""-$i"; done'


def _connected_shell(page: Page) -> Locator:
    """Open a shell from the Workspace rail and return its connected terminal view."""
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("button", name="Open new").click()
    page.get_by_role("menuitem", name=re.compile("Shell")).click()
    terminal = rail.get_by_test_id("terminal-view").last
    expect(terminal).to_have_attribute("data-state", "connected", timeout=60_000)
    return terminal


def _await_shell_ready(page: Page, textarea: Locator, tmp_path: Path) -> None:
    """Retype a ``touch`` until it lands, so the shell is running what's typed."""
    ready = tmp_path / "shell_ready.txt"
    for _ in range(4):
        textarea.focus()
        page.keyboard.press("Control+c")
        page.keyboard.type(f"touch {ready}")
        page.keyboard.press("Enter")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if ready.exists():
                return
            time.sleep(0.25)
    raise AssertionError("the shell never ran the readiness command")


def test_cmd_f_finds_text_in_terminal_output(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    base_url, session_id = terminal_session
    page.add_init_script(_MAC)
    page.goto(f"{base_url}/c/{session_id}")
    terminal = _connected_shell(page)
    textarea = terminal.locator("textarea.xterm-helper-textarea")
    _await_shell_ready(page, textarea, tmp_path)
    page.keyboard.type(_PRINT_NEEDLES)
    page.keyboard.press("Enter")

    page.keyboard.press("Meta+f")
    find_bar = terminal.get_by_role("search", name="Find in terminal")
    field = find_bar.get_by_role("textbox", name="Find in terminal")
    expect(field).to_be_focused()

    field.fill("needle-")
    status = find_bar.get_by_test_id("terminal-find-status")
    # The newest output is where a search starts.
    expect(status).to_have_text("3 of 3", timeout=15_000)
    # Every match is highlighted, and the selected one again on top.
    expect(terminal.locator(".xterm-find-result-decoration")).to_have_count(4)
    page.screenshot(path=str(tmp_path / "terminal-find-light.png"))

    field.press("Shift+Enter")
    expect(status).to_have_text("2 of 3")
    field.press("Enter")
    expect(status).to_have_text("3 of 3")
    field.press("Enter")
    expect(status).to_have_text("1 of 3")

    field.fill("needle-9")
    expect(status).to_have_text("No results")
    field.fill("needle-")
    expect(status).not_to_have_text("No results")

    page.emulate_media(color_scheme="dark")
    expect(terminal).to_have_attribute("data-terminal-theme", "dark")
    expect(terminal.locator(".xterm-find-result-decoration")).to_have_count(4)
    page.screenshot(path=str(tmp_path / "terminal-find-dark.png"))

    field.press("Escape")
    expect(find_bar).to_have_count(0)
    expect(terminal.locator(".xterm-find-result-decoration")).to_have_count(0)
    expect(textarea).to_be_focused()
