"""A message sent while Claude shows the detailed transcript view leaves the view first.

Newer Claude Code versions list the view's scroll and open-in-editor keys in its
footer. This drives a real server, runner and tmux pane with a stand-in Claude TUI
that opens in that view: the message must close it with Ctrl+O once, then reach
the composer, without a failure card.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import httpx
import pytest

from tests._helpers.native_session import create_native_session
from tests._helpers.session import send_user_text
from tests.e2e.test_claude_native_sign_in_hold_e2e import _errors, _items, _pane, _sent, _wait
from tests.e2e.test_native_terminal_start_error_log_correlation_e2e import (
    _bind_session,
    _native_stack,
)

pytestmark = [
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required"),
    pytest.mark.timeout(300),
]

_TRANSCRIPT_VIEW_TUI = """\
import os, sys, termios, tty

PROMPT_GLYPH = "\\u276f"
RULE = "\\u2500" * 60
FOOTER = (
    "  Showing detailed transcript \\u00b7 ctrl+o to toggle \\u00b7 \\u2191\\u2193 scroll"
    " \\u00b7 v to open in code \\u00b7 ? for shortcuts          verbose"
)
TOGGLES = sys.argv[1]


def render(viewing, draft, transcript):
    sys.stdout.write("\\x1b[2J\\x1b[H")
    for line in transcript:
        sys.stdout.write(line + "\\r\\n")
    sys.stdout.write(RULE + "\\r\\n")
    if viewing:
        sys.stdout.write(FOOTER + "\\r\\n")
    else:
        sys.stdout.write(PROMPT_GLYPH + " " + draft + "\\r\\n")
        sys.stdout.write(RULE + "\\r\\n")
    sys.stdout.flush()


def main():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    viewing = True
    chars = []
    transcript = ["\\u25cf The checks passed."]
    render(viewing, "", transcript)
    try:
        while True:
            data = os.read(fd, 1)
            if not data or data[0] == 3:
                break
            byte = data[0]
            if byte == 15:  # Ctrl+O toggles the detailed transcript view
                viewing = not viewing
                with open(TOGGLES, "a") as toggles:
                    toggles.write("toggle\\n")
                render(viewing, "".join(chars), transcript)
                continue
            if viewing:
                continue  # The view takes no draft input.
            if byte == 13:
                if chars:
                    transcript.append("sent: " + "".join(chars))
                    chars = []
                    render(viewing, "", transcript)
                continue
            if byte < 0x20:
                continue
            chars.append(chr(byte))
            render(viewing, "".join(chars), transcript)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


main()
"""


def _launcher_script(tui: Path, toggles: Path) -> str:
    return (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.325 (Claude Code)"; exit 0; fi\n'
        'case "$1" in -p|--print) exit 0 ;; -*) ;; ?*) exit 0 ;; esac\n'
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(tui))} {shlex.quote(str(toggles))}\n"
    )


def test_message_leaves_the_scroll_footer_transcript_view_then_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tui = tmp_path / "claude-tui.py"
    tui.write_text(_TRANSCRIPT_VIEW_TUI)
    toggles = tmp_path / "toggles"
    message = f"follow-up-{uuid.uuid4().hex[:8]}"
    with (
        tempfile.TemporaryDirectory(prefix="omni-transcript-view-") as native_tmp,
        contextlib.ExitStack() as resources,
    ):
        monkeypatch.setenv("TMPDIR", native_tmp)
        stack = resources.enter_context(_native_stack(tmp_path, _launcher_script(tui, toggles)))
        client = resources.enter_context(
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120)
        )
        session_id = create_native_session(client, stack.base_url, harness="claude")["session_id"]
        _bind_session(stack, session_id)
        send_user_text(client, session_id=session_id, text=message)
        adverts = _wait(
            lambda: list(Path(native_tmp).rglob("tmux.json")),
            timeout=20,
            describe=lambda: "the Claude pane was never advertised",
        )
        advert = json.loads(adverts[0].read_text())
        _wait(
            lambda: message in _sent(_pane(advert)),
            timeout=120,
            describe=lambda: (
                f"the message never reached Claude:\n{_pane(advert)}\n{stack.runner_log_tail()}"
            ),
        )
        assert _sent(_pane(advert)) == [message]
        assert toggles.read_text().splitlines() == ["toggle"]
        failures = [
            error
            for error in _errors(_items(client, stack.base_url, session_id))
            if error.get("level") != "info"
        ]
        assert not failures, failures
