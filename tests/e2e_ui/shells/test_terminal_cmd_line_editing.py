"""E2E: macOS Cmd line-editing shortcuts in the session terminal.

On macOS the standard readline-style Cmd shortcuts in a session's terminal
did nothing useful:

- **Cmd+Backspace** should kill to the start of the line (Ctrl-U, ``0x15``),
- **Cmd+Left** should move the cursor to the start of the line (Ctrl-A,
  ``0x01``),
- **Cmd+Right** should move the cursor to the end of the line (Ctrl-E,
  ``0x05``),
- **Option+Left / Option+Right** should move back and forward a word (ESC b /
  ESC f), as Ghostty and iTerm send them on macOS,

because ``terminalKeyEventPayload`` (``web/src/components/blocks/
TerminalSession.ts``) used to map only Shift+Enter, and xterm.js has no
default binding for ``metaKey`` combos: Cmd+Left/Right produced no bytes at
all, and Cmd+Backspace fell through to a plain single-char DEL. Option+Left/Right
reach xterm.js, which sends the modified cursor keys (ESC [1;3D / ESC [1;3C)
that a default bash or zsh prompt doesn't bind, so the cursor didn't move a word.

Each test drives the real journey: open a shell from the workspace rail's
"+" menu, type a command line, press the Cmd shortcut, and finish the line so
that the *shell's own line editing* proves where the cursor was. The typed
line is arranged so the command only produces its file side-effect when the
shortcut performed its readline operation — e.g. for Cmd+Backspace the test
types a poison prefix, presses Cmd+Backspace (which must kill the whole
line), then types ``touch <file>``; on the buggy build the poison prefix
survives, the garbled line runs as an ``echo``/not-found, and the file never
appears. xterm renders to a canvas (stdout is not in the DOM), so the file
side-effect plus the bytes observed on the terminal-attach WebSocket are the
machine-checkable signals.

A readiness handshake (a ``touch`` that must land before the scenario) makes
sure the PTY's shell is accepting and executing input before any Cmd keys are
sent, so the assertions can only fail on the shortcut behavior itself.

All tests use the function-scoped ``terminal_session`` fixture (the
``zsh``-declaring agent, runner-bound session); the launched shell is
actually ``bash --noprofile --norc``, whose default emacs bindings implement
Ctrl-A / Ctrl-E / Ctrl-U — exactly what the fix is expected to send.

Ctrl+/ must likewise reach the shell as Ctrl-_ (``0x1F``, Codex's side-thread
toggle) instead of opening Omnigent's Keyboard shortcuts dialog.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.conftest import open_right_rail

# Readline control bytes the Cmd shortcuts are expected to transmit.
CTRL_A = b"\x01"  # cursor to line start (Cmd+Left)
CTRL_E = b"\x05"  # cursor to line end   (Cmd+Right)
CTRL_U = b"\x15"  # kill to line start   (Cmd+Backspace)
CTRL_UNDERSCORE = b"\x1f"  # unit separator     (Ctrl+/)
ESC_B = b"\x1bb"  # back a word          (Option+Left, macOS)
ESC_F = b"\x1bf"  # forward a word       (Option+Right, macOS)


def _switch_to_default_zsh(page: Page, textarea: Locator, tmp_path: Path) -> None:
    """Replace the shell with zsh as it starts with no rc files, in its emacs keymap.

    macOS's default shell. Unlike bash's readline, its keymap binds the word moves only to
    ESC b / ESC f, not to the modified cursor keys xterm.js sends for Option+Left/Right.
    """
    if shutil.which("zsh") is None:
        pytest.skip("zsh isn't installed where the runner starts its shells")
    page.keyboard.type("exec zsh -f")
    page.keyboard.press("Enter")
    _await_shell_ready(page, textarea, tmp_path, prefix="bindkey -e; ", name="zsh_ready.txt")


# The page reports macOS, where the terminal sends Option+Left/Right as word moves.
_AS_MACOS = """
Object.defineProperty(navigator, "platform", { get: () => "MacIntel" });
Object.defineProperty(navigator, "userAgentData", { get: () => ({ platform: "macOS" }) });
"""


def _open_new_shell(page: Page) -> None:
    """Create a shell via the tab strip's "+" -> Shell menu.

    Mirrors ``shells/test_new_shell.py``: opens the desktop Workspace rail
    and picks the single declared terminal type, which launches it directly.

    :param page: Playwright page already navigated to ``/c/{id}``.
    """
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("button", name="Open new").click()
    page.get_by_role("menuitem", name=re.compile("Shell")).click()


def _capture_attach_frames(page: Page) -> list[bytes]:
    """Record every payload the page sends on terminal-attach WebSockets.

    Registered before navigation so the attach socket — opened
    asynchronously once the shell's xterm mounts — cannot slip through.
    Keystrokes are sent as binary frames; text frames are kept too (encoded)
    so the diagnostic trail is complete.

    :param page: Playwright page, not yet navigated.
    :returns: A list that fills in as frames are sent.
    """
    frames: list[bytes] = []

    def _on_ws(ws: object) -> None:
        url = ws.url  # type: ignore[attr-defined]
        if "/attach" not in url:
            return

        def _on_frame(payload: str | bytes) -> None:
            frames.append(payload if isinstance(payload, bytes) else payload.encode())

        ws.on("framesent", _on_frame)  # type: ignore[attr-defined]

    page.on("websocket", _on_ws)
    return frames


def _connected_shell_textarea(page: Page) -> Locator:
    """Open a shell and return its focused xterm input textarea.

    Waits for the rail shell's xterm to report a live attach before
    returning — input typed before the WS attach opens is dropped. A shell
    occasionally sticks in ``connecting`` on a loaded box (the attach WS
    loses the race with the PTY spawn), so a stuck shell is closed and
    reopened rather than failing the test on harness weather.

    :param page: Playwright page already navigated to ``/c/{id}``.
    :returns: The shell's ``xterm-helper-textarea`` locator, focused.
    """
    rail = page.get_by_role("complementary", name="Workspace")
    last_error: AssertionError | None = None
    for _ in range(3):
        _open_new_shell(page)
        terminal_view = rail.get_by_test_id("terminal-view").last
        expect(terminal_view).to_be_visible(timeout=60_000)
        try:
            expect(terminal_view).to_have_attribute("data-state", "connected", timeout=30_000)
        except AssertionError as exc:
            last_error = exc
            # Close the stuck tab (confirming the kill) and retry fresh.
            rail.get_by_role("button", name=re.compile(r"^Close (?!right panel$)")).last.click()
            page.get_by_role("button", name=re.compile("Close")).last.click()
            page.wait_for_timeout(1_000)
            continue
        textarea = terminal_view.locator("textarea.xterm-helper-textarea")
        textarea.focus()
        return textarea
    raise AssertionError(f"shell never connected after 3 attempts: {last_error}")


def _wait_for_file(path: Path, timeout_s: float) -> bool:
    """Poll for *path* to exist.

    :param path: File the shell command is expected to create.
    :param timeout_s: How long to keep polling.
    :returns: True when the file appeared within the deadline.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.25)
    return False


def _await_shell_ready(
    page: Page, textarea: Locator, tmp_path: Path, prefix: str = "", name: str = "shell_ready.txt"
) -> None:
    """Prove the PTY's shell is accepting and executing typed input.

    The xterm attach connects before bash finishes starting, so keystrokes
    typed immediately can be swallowed. Types a ``touch`` and waits for its
    file, retyping a few times, so every later assertion can only fail on
    the Cmd-shortcut behavior itself.

    :param page: Playwright page with the shell focused.
    :param textarea: The shell's xterm input textarea.
    :param tmp_path: Pytest temp dir shared with the runner-local shell.
    :param prefix: Typed before the ``touch``, such as switching the shell's keymap.
    :param name: The readiness file, new for each shell this proves ready.
    """
    ready = tmp_path / name
    for _ in range(4):
        textarea.focus()
        # Ctrl+C aborts any partially-delivered previous attempt so retries
        # always start from a clean prompt line.
        page.keyboard.press("Control+c")
        page.keyboard.type(f"{prefix}touch {ready}")
        page.keyboard.press("Enter")
        if _wait_for_file(ready, timeout_s=8.0):
            return
    raise AssertionError(
        "shell never executed the readiness command; cannot exercise Cmd shortcuts"
    )


def _run_line_and_expect_file(
    page: Page, marker: Path, frames: list[bytes], expected_byte: bytes, shortcut: str
) -> None:
    """Submit the composed line and assert the shortcut's observable outcome.

    :param page: Playwright page with the shell focused.
    :param marker: File the line creates only if the shortcut worked.
    :param frames: Captured attach-WS payloads (diagnostic + wire check).
    :param expected_byte: Control byte the shortcut must transmit.
    :param shortcut: Human-readable shortcut name for the failure message.
    """
    page.keyboard.press("Enter")
    file_created = _wait_for_file(marker, timeout_s=15.0)
    sent = b"".join(frames)
    assert expected_byte in sent and file_created, (
        f"{shortcut} did not perform its readline line edit: expected the "
        f"terminal to transmit {expected_byte!r} and the edited command to "
        f"create {marker.name} (created={file_created}); bytes sent on the "
        f"attach WebSocket: {sent!r}"
    )


def test_cmd_backspace_kills_to_line_start(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """Cmd+Backspace deletes to the start of the line (Ctrl-U).

    Journey: open a shell → type a poison prefix → press Cmd+Backspace →
    type ``touch <marker>`` → Enter. Only if Cmd+Backspace killed the whole
    line does the clean ``touch`` run and the marker appear; on the buggy
    build the prefix survives (xterm sends at most a single-char DEL) and
    the garbled line creates nothing.
    """
    base_url, session_id = terminal_session
    frames = _capture_attach_frames(page)
    page.goto(f"{base_url}/c/{session_id}")
    textarea = _connected_shell_textarea(page)
    _await_shell_ready(page, textarea, tmp_path)

    marker = tmp_path / "cmd_backspace.ok"
    page.keyboard.type("echo poison_prefix_line_kill")
    page.keyboard.press("Meta+Backspace")
    page.keyboard.type(f"touch {marker}")
    _run_line_and_expect_file(page, marker, frames, CTRL_U, "Cmd+Backspace")


def test_cmd_left_moves_cursor_to_line_start(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """Cmd+Left moves the cursor to the start of the line (Ctrl-A).

    Journey: open a shell → type the tail of a ``touch`` command → press
    Cmd+Left → type the head → Enter. Only if Cmd+Left jumped to the line
    start does the head land in front of the tail and the marker appear; on
    the buggy build no bytes are sent, the cursor stays put, and the
    reversed line fails.
    """
    base_url, session_id = terminal_session
    frames = _capture_attach_frames(page)
    page.goto(f"{base_url}/c/{session_id}")
    textarea = _connected_shell_textarea(page)
    _await_shell_ready(page, textarea, tmp_path)

    marker = tmp_path / "cmd_left.ok"
    page.keyboard.type(f"{marker}")
    page.keyboard.press("Meta+ArrowLeft")
    page.keyboard.type("touch ")
    _run_line_and_expect_file(page, marker, frames, CTRL_A, "Cmd+Left")


def test_cmd_right_moves_cursor_to_line_end(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """Cmd+Right moves the cursor to the end of the line (Ctrl-E).

    Journey: open a shell → type a ``touch`` command missing its suffix →
    Ctrl+A (a binding that works today) to jump to the line start → press
    Cmd+Right → type the suffix → Enter. Only if Cmd+Right returned the
    cursor to the line end does the suffix complete the path and the marker
    appear; on the buggy build no bytes are sent, the suffix lands at the
    line start, and the reversed line fails.
    """
    base_url, session_id = terminal_session
    frames = _capture_attach_frames(page)
    page.goto(f"{base_url}/c/{session_id}")
    textarea = _connected_shell_textarea(page)
    _await_shell_ready(page, textarea, tmp_path)

    marker = tmp_path / "cmd_right.ok"
    stem = str(marker)[: -len(".ok")]
    page.keyboard.type(f"touch {stem}")
    page.keyboard.press("Control+a")
    page.keyboard.press("Meta+ArrowRight")
    page.keyboard.type(".ok")
    _run_line_and_expect_file(page, marker, frames, CTRL_E, "Cmd+Right")


def test_ctrl_slash_reaches_the_shell_as_ctrl_underscore(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """Ctrl+/ runs the shell's Ctrl-_ binding and opens no Omnigent dialog."""
    base_url, session_id = terminal_session
    frames = _capture_attach_frames(page)
    page.goto(f"{base_url}/c/{session_id}")
    textarea = _connected_shell_textarea(page)
    _await_shell_ready(page, textarea, tmp_path)

    bound = tmp_path / "ctrl_underscore_bound.txt"
    marker = tmp_path / "ctrl_slash.ok"
    page.keyboard.type(f"bind -x '\"\\C-_\": touch {marker}' && touch {bound}")
    page.keyboard.press("Enter")
    assert _wait_for_file(bound, timeout_s=10.0), "bash did not accept the Ctrl-_ binding"

    page.keyboard.press("Control+Slash")
    file_created = _wait_for_file(marker, timeout_s=10.0)
    dialog_open = page.get_by_role("dialog", name="Keyboard shortcuts").is_visible()
    sent = b"".join(frames)
    assert CTRL_UNDERSCORE in sent and file_created and not dialog_open, (
        f"Ctrl+/ did not reach the shell as {CTRL_UNDERSCORE!r}: binding ran={file_created}, "
        f"Keyboard shortcuts dialog open={dialog_open}; bytes sent on the attach "
        f"WebSocket: {sent!r}"
    )


def test_option_left_moves_back_a_word_on_macos(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """Option+Left moves the cursor back a word (ESC b) on macOS.

    Journey: open a shell, as macOS's default zsh → type ``touch optleft`` in the test's
    folder → press Option+Left → type a prefix → Enter. Only if Option+Left moved the
    cursor to the start of that last word does the prefix land in front of it
    and the marker appear; a cursor that stays put, or stray bytes, name
    another file.
    """
    base_url, session_id = terminal_session
    page.add_init_script(_AS_MACOS)
    frames = _capture_attach_frames(page)
    page.goto(f"{base_url}/c/{session_id}")
    textarea = _connected_shell_textarea(page)
    _await_shell_ready(page, textarea, tmp_path)
    _switch_to_default_zsh(page, textarea, tmp_path)

    marker = tmp_path / "wordoptleft"
    # A plain last word: zsh counts "/" and "." as part of a word, as bash doesn't.
    page.keyboard.type(f"cd {tmp_path} && touch optleft")
    page.keyboard.press("Alt+ArrowLeft")
    page.keyboard.type("word")
    _capture_shell_both_schemes(page, "option-left-word")
    _run_line_and_expect_file(page, marker, frames, ESC_B, "Option+Left")


def test_option_right_moves_forward_a_word_on_macos(
    page: Page, terminal_session: tuple[str, str], tmp_path: Path
) -> None:
    """Option+Right moves the cursor forward a word (ESC f) on macOS.

    Journey: open a shell, as macOS's default zsh → type ``touch wordright`` in the test's
    folder → Option+Left to the start of that last word → press Option+Right →
    type ``.ok`` → Enter. Only if Option+Right moved the cursor past the word, to
    the line's end, does the marker appear; a cursor left before the word names
    ``.okwordright``.
    """
    base_url, session_id = terminal_session
    page.add_init_script(_AS_MACOS)
    frames = _capture_attach_frames(page)
    page.goto(f"{base_url}/c/{session_id}")
    textarea = _connected_shell_textarea(page)
    _await_shell_ready(page, textarea, tmp_path)
    _switch_to_default_zsh(page, textarea, tmp_path)

    marker = tmp_path / "wordright.ok"
    # zsh's forward-word stops at the next word's start, bash's at this one's end: with no
    # word after it, both reach the line's end.
    page.keyboard.type(f"cd {tmp_path} && touch wordright")
    page.keyboard.press("Alt+ArrowLeft")
    page.keyboard.press("Alt+ArrowRight")
    page.keyboard.type(".ok")
    _run_line_and_expect_file(page, marker, frames, ESC_F, "Option+Right")


def _capture_shell_both_schemes(page: Page, name: str) -> None:
    """Save the shell as ``name``-light/-dark.png under OMNIGENT_E2E_CAPTURES, when it's set."""
    target = os.environ.get("OMNIGENT_E2E_CAPTURES")
    if not target:
        return
    shell = (
        page.get_by_role("complementary", name="Workspace").get_by_test_id("terminal-view").last
    )
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        page.wait_for_timeout(300)
        shell.screenshot(path=str(Path(target, f"{name}-{scheme}.png")))
    page.emulate_media(color_scheme="light")

