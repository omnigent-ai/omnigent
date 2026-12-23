"""E2E: a phone can send Esc, Tab, arrows and Ctrl chords to a terminal.

A phone's on-screen keyboard has no Esc, Tab, arrow or Ctrl keys, so without
touch controls a terminal program can't be sent Ctrl+B (for example, Claude
Code's "run in background"), Esc, or history navigation from a phone.

Journey, on a touch phone-profile browser against a real shell:

1. Open a shell from the header menu, the way a phone user does.
2. Put the shell's tty in raw mode and record every byte the foreground
   program reads to a file, then dismiss the keyboard (blur the terminal).
3. Tap Esc, Tab, Up and Left on the terminal's key bar.
4. Tap Ctrl, then type ``b`` and ``c`` with the on-screen keyboard
   (``insertText``, as a soft keyboard delivers it).
5. The program read exactly Esc, Tab, the two arrow sequences, Ctrl+B, and
   a plain ``c``: Ctrl applies to one typed character only.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import Browser, ViewportSize, expect

from tests._helpers.polling import poll_until

# iPhone-12-class portrait viewport, below the ``md`` breakpoint, so the
# phone header menu is the way to open a shell.
_PHONE_VIEWPORT: ViewportSize = {"width": 390, "height": 844}

# Esc, Tab, Up, Left (cursor keys in normal mode), Ctrl+B, then a plain "c".
_EXPECTED_BYTES = b"\x1b\t\x1b[A\x1b[D\x02c"


def test_phone_sends_control_keys_to_terminal_program(
    browser: Browser,
    terminal_session: tuple[str, str],
    tmp_path: Path,
) -> None:
    """Taps on the terminal key bar reach the program as the matching key bytes.

    :param browser: Playwright browser; the test opens its own touch phone context.
    :param terminal_session: ``(base_url, session_id)`` of a runner-bound
        session whose agent declares a shell.
    :param tmp_path: Holds the file the shell program writes its input to.
    """
    base_url, session_id = terminal_session
    received = tmp_path / "received.bin"

    context = browser.new_context(viewport=_PHONE_VIEWPORT, has_touch=True, is_mobile=True)
    try:
        page = context.new_page()
        page.goto(f"{base_url}/c/{session_id}")

        page.get_by_role("button", name="Conversation actions").click()
        shells_entry = page.get_by_role("menuitem", name="Shells", exact=True)
        expect(shells_entry).to_be_visible(timeout=10_000)
        shells_entry.click()
        drawer = page.get_by_test_id("shells-panel-drawer")
        expect(drawer).to_have_attribute("data-state", "open")
        drawer.get_by_role("button", name="New shell").click()

        terminal_view = page.locator('[data-testid="terminal-view"]:visible').first
        expect(terminal_view).to_be_visible(timeout=60_000)
        expect(terminal_view).to_have_attribute("data-state", "connected", timeout=30_000)

        # Set up the recorder with typed input; the bar is what's under test.
        textarea = terminal_view.locator("textarea.xterm-helper-textarea")
        textarea.focus()
        page.keyboard.type(f"stty raw -echo; cat > '{received}'")
        page.keyboard.press("Enter")
        # The recorder runs in the real shell before any key is tapped; the raw
        # tty holds anything sent before cat starts reading.
        poll_until(received.exists, timeout_s=15)
        assert received.read_bytes() == b"", f"recorder started dirty: {received.read_bytes()!r}"

        # Dismiss the on-screen keyboard, as when watching a long command run.
        textarea.blur()

        keys = terminal_view.get_by_role("toolbar", name="Terminal keys")
        expect(keys).to_be_visible(timeout=5_000)
        for name in ("Esc", "Tab", "Up", "Left"):
            keys.get_by_role("button", name=name, exact=True).tap()

        ctrl = keys.get_by_role("button", name="Ctrl", exact=True)
        expect(ctrl).to_have_attribute("aria-pressed", "false")
        ctrl.tap()
        expect(ctrl).to_have_attribute("aria-pressed", "true")
        # Ctrl brings up the keyboard so the next letter can be typed.
        expect(textarea).to_be_focused()
        page.keyboard.insert_text("b")
        expect(ctrl).to_have_attribute("aria-pressed", "false")
        page.keyboard.insert_text("c")

        poll_until(lambda: len(received.read_bytes()) >= len(_EXPECTED_BYTES), timeout_s=10)
        page.wait_for_timeout(500)  # custom-lint: disable=sleep-then-assert -- trailing bytes
        assert received.read_bytes() == _EXPECTED_BYTES, (
            f"program read {received.read_bytes()!r}, expected {_EXPECTED_BYTES!r}"
        )
        expect(terminal_view).to_have_attribute("data-state", "connected")
    finally:
        context.close()
