"""A message sent while a titled session's input box holds a scrolled draft is sent.

A draft taller than the input box scrolls, and Claude Code labels the box's opening
rule "↑ N more". A session with a title keeps that title on the same rule. This
drives a real server, runner and tmux pane with a stand-in Claude TUI that opens on
such a box: the draft must be cleared and the message must reach the composer once,
without a failure card. A plain scrolled rule is the control.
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

_SCROLLED_DRAFT_TUI = """\
import os, sys, termios, tty

RULE = "\\u2500"
TITLE = sys.argv[1]
# Ctrl+K and Ctrl+U in the keyboard protocol Claude Code reads.
CLEAR_KEYS = {"107;5u", "117;5u"}
DRAFT = [
    "  rerun the failing suite, and summarise which tests",
    "  still fail with a one-line cause for each.",
]


def opening_rule(scrolled):
    label = RULE * 3 + " \\u2191 3 more " if scrolled else ""
    title = " " + TITLE + " " + RULE if TITLE else ""
    return label + RULE * (60 - len(label) - len(title)) + title


def render(scrolled, draft, transcript):
    sys.stdout.write("\\x1b[2J\\x1b[H")
    for line in transcript:
        sys.stdout.write(line + "\\r\\n")
    sys.stdout.write(opening_rule(scrolled) + "\\r\\n")
    rows = DRAFT if scrolled else ["\\u276f " + draft]
    for row in rows:
        sys.stdout.write(row + "\\r\\n")
    sys.stdout.write(RULE * 60 + "\\r\\n")
    sys.stdout.write("  Opus 5.5 \\u2502 high \\u2502 38.4k/1M \\u2502 ~/project\\r\\n")
    sys.stdout.flush()


def read_sequence(fd):
    # Returns the parameters and final byte of a CSI sequence, or "" for a lone Escape.
    first = os.read(fd, 1)
    if first != b"[":
        return ""
    body = b""
    while True:
        byte = os.read(fd, 1)
        body += byte
        if 0x40 <= byte[0] <= 0x7E:
            return body.decode()


def main():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    scrolled = True
    chars = []
    transcript = ["\\u273b Worked for 6m 51s \\u00b7 done 10:18 PM"]
    render(scrolled, "", transcript)
    try:
        while True:
            data = os.read(fd, 1)
            if not data or data[0] == 3:
                break
            byte = data[0]
            if byte == 27:
                # A lone Escape leaves the draft in place; only the clear keys edit it.
                if read_sequence(fd) in CLEAR_KEYS:
                    scrolled = False
                    chars = []
                    render(scrolled, "", transcript)
                continue
            if scrolled:
                continue  # Typing lands below the hidden draft rows.
            if byte == 13:
                if chars:
                    transcript.append("sent: " + "".join(chars))
                    chars = []
                    render(scrolled, "", transcript)
                continue
            if byte < 0x20:
                continue
            chars.append(chr(byte))
            render(scrolled, "".join(chars), transcript)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


main()
"""


def _launcher_script(tui: Path, title: str) -> str:
    return (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.332 (Claude Code)"; exit 0; fi\n'
        'case "$1" in -p|--print) exit 0 ;; -*) ;; ?*) exit 0 ;; esac\n'
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(tui))} {shlex.quote(title)}\n"
    )


@pytest.mark.parametrize("title", ["", "fix flaky suite"], ids=["plain-rule", "titled-rule"])
def test_message_clears_a_scrolled_draft_then_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    tui = tmp_path / "claude-tui.py"
    tui.write_text(_SCROLLED_DRAFT_TUI)
    message = f"follow-up-{uuid.uuid4().hex[:8]}"
    with (
        tempfile.TemporaryDirectory(prefix="omni-scrolled-draft-") as native_tmp,
        contextlib.ExitStack() as resources,
    ):
        monkeypatch.setenv("TMPDIR", native_tmp)
        stack = resources.enter_context(_native_stack(tmp_path, _launcher_script(tui, title)))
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
            timeout=90,
            describe=lambda: (
                f"the message never reached Claude:\n{_pane(advert)}\n"
                f"{_errors(_items(client, stack.base_url, session_id))}\n"
                f"{stack.runner_log_tail()}"
            ),
        )
        assert _sent(_pane(advert)) == [message]
        failures = [
            error
            for error in _errors(_items(client, stack.base_url, session_id))
            if error.get("level") != "info"
        ]
        assert not failures, failures
