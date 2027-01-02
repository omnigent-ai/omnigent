"""E2E regression: claude-native message delivery survives a transiently
unresponsive Claude Code TUI.

The failure mode this guards: a user sends a message from the Omnigent web
chat to a ``claude-native`` session; the bridge pastes the draft into Claude
Code's TUI input box and the draft visibly commits, but the TUI is
unresponsive at submit time (a CPU-starved host, a paste-coalescing burst) and
does not process the submit ``Enter`` for tens of seconds. The bridge used to
give up after a fixed 10s window and raise "The message was not delivered";
``ClaudeNativeExecutor.run_turn`` then logged ``claude-native: failed to
deliver message to harness`` and yielded an ``ExecutorError``, which the
runner surfaced to the web UI as a failed turn -- even though the committed
draft would have delivered moments later once the TUI caught up.

This test drives the REAL transport end to end: a real ``tmux`` server on a
private socket advertised through the production ``write_tmux_target``, and a
fake Claude TUI that renders the framed chat composer, visibly commits the
pasted draft, then STALLS (stops reading stdin, queueing input in the pty)
past the whole submit window before recovering and processing the queued
submit. The TUI has not read the queued Enter yet, so the bridge must keep
waiting instead of reporting the message undelivered moments before it runs.
Delivery must succeed:

- ``inject_user_message`` -- the public bridge delivery call -- returns
  instead of raising the delivery-timeout ``RuntimeError``.
- ``ClaudeNativeExecutor.run_turn`` yields ``TurnComplete`` -- not the
  ``ExecutorError`` failed turn -- and never logs the delivery failure.
- No extra Enter reaches the TUI after the submit: re-sent Enters that queued
  behind the unread one would replay into the turn the message started.

Runs with no LLM, no ``claude`` binary and no server -- only ``tmux``::

    pytest tests/e2e/test_claude_native_delivery_timeout_e2e.py -v
"""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native.bridge import (
    _BRIDGE_ROOT,
    _SUBMIT_VERIFY_TIMEOUT_S,
    _capture_pane,
    inject_user_message,
    write_tmux_target,
)
from omnigent.inner.claude_native_executor import ClaudeNativeExecutor
from omnigent.inner.executor import ExecutorError, TurnComplete
from omnigent.terminals import program_status

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux on PATH")

# The user message delivered from the web chat. Its first line is the needle
# the bridge looks for in the input box to confirm the paste committed.
_MESSAGE = "deliver me despite a slow tui"

# How long the fake TUI stays unresponsive after the draft commits: past the
# whole submit window, as Claude Code stalls on a starved host. Tied to the
# window constant so the stall keeps crossing it if the window is tuned.
_TUI_STALL_S = _SUBMIT_VERIFY_TIMEOUT_S + 10.0

# Upper bound on how long a single delivery may take: the stall plus slack for
# tmux/readiness overhead and queued-input replay.
_DELIVERY_BOUND_S = _TUI_STALL_S + 10.0


# The fake Claude TUI. It renders the framed composer Claude Code shows -- a
# box rule, a prompt row, a closing rule -- so the bridge's readiness gate and
# draft-visibility poll both pass and the pasted draft is seen to land. Once
# the draft contains the expected message (argv[1]) it goes unresponsive for
# argv[2] seconds -- stdin queues in the pty, exactly like a CPU-starved TUI
# at submit time -- then recovers and processes the queued submit Enter, which
# moves the draft into the transcript and clears the input box.
_FAKE_CLAUDE_TUI = """\
import os, sys, termios, time, tty

PROMPT_GLYPH = "\\u276f"
RULE = "\\u2500" * 30
STALL_TRIGGER = sys.argv[1]
STALL_S = float(sys.argv[2])
# "swallow-enter": after the trigger, keep reading but treat Enter as ignored,
# like a responsive TUI that rejects the submit (the draft stays in the box).
SWALLOW_ENTER = sys.argv[3:4] == ["swallow-enter"]


def render(draft, transcript, empty_enters):
    sys.stdout.write("\\x1b[2J\\x1b[H")
    for line in transcript:
        sys.stdout.write(line + "\\r\\n")
    sys.stdout.write("empty enters: " + str(empty_enters) + "\\r\\n")
    sys.stdout.write(RULE + "\\r\\n")
    sys.stdout.write(PROMPT_GLYPH + " " + draft + "\\r\\n")
    sys.stdout.write(RULE + "\\r\\n")
    sys.stdout.flush()


def main():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    chars = []
    transcript = []
    stalled = False
    empty_enters = 0
    render("", transcript, empty_enters)
    try:
        while True:
            data = os.read(fd, 1)
            if not data:
                break
            byte = data[0]
            if byte == 3:  # Ctrl-C tears the pane down cleanly on teardown
                break
            if byte == 13:  # Enter submits a non-empty draft
                if SWALLOW_ENTER and stalled:
                    continue
                if chars:
                    transcript.append("sent: " + "".join(chars))
                    chars = []
                else:
                    empty_enters += 1
                render("", transcript, empty_enters)
                continue
            if byte < 0x20:
                # Other control bytes (Escape, Ctrl-A/Ctrl-K, the ESC of
                # bracketed-paste markers) are swallowed.
                continue
            chars.append(chr(byte))
            render("".join(chars), transcript, empty_enters)
            if not stalled and STALL_TRIGGER in "".join(chars):
                # The draft has visibly committed; go unresponsive past the
                # legacy fixed submit window while input queues in the pty.
                stalled = True
                if not SWALLOW_ENTER:
                    time.sleep(STALL_S)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


main()
"""


@pytest.fixture
def stalling_claude_pane(request: pytest.FixtureRequest) -> Iterator[tuple[Path, str]]:
    """A claude-native bridge dir advertising a real tmux pane whose fake TUI
    commits the pasted draft, stalls past the submit window, then accepts the
    queued submit.

    With ``request.param`` true the TUI runs behind the production program-status
    relay, as a default Claude launch does: the relay drains the pane's terminal
    into an inner one, where the unread Enter then waits.

    Yields the bridge dir and the tmux socket path. The tmux server is always
    killed on teardown, even when the test body raises.
    """
    work = Path(tempfile.mkdtemp(prefix="slowtui-"))
    # Keep the socket path short: a long path overflows the AF_UNIX limit.
    socket_path = work / "t.sock"
    tui_path = work / "fake_claude_tui.py"
    tui_path.write_text(_FAKE_CLAUDE_TUI, encoding="utf-8")
    command = [sys.executable, str(tui_path), _MESSAGE, str(_TUI_STALL_S)]
    if getattr(request, "param", False):
        command = [
            sys.executable,
            str(Path(program_status.__file__)),
            "--state-file",
            str(work / "program-status.json"),
            "--app",
            "claude-code",
            "--",
            *command,
        ]

    subprocess.run(
        [
            "tmux",
            "-S",
            str(socket_path),
            "new-session",
            "-d",
            "-s",
            "claude",
            "-x",
            "80",
            "-y",
            "24",
            *command,
        ],
        check=True,
        timeout=30.0,
    )

    # The bridge validates its dir sits under the trusted claude-native root,
    # so the fixture cannot use the temp dir for it.
    bridge_dir = _BRIDGE_ROOT / f"slowtui-{uuid.uuid4().hex}"
    write_tmux_target(bridge_dir, socket_path=socket_path, tmux_target="claude")

    # Give the fake TUI a beat to paint the composer before delivery starts.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if "❯" in _capture_pane(str(socket_path), "claude"):
            break
        time.sleep(0.1)

    try:
        yield bridge_dir, str(socket_path)
    finally:
        subprocess.run(
            ["tmux", "-S", str(socket_path), "kill-server"],
            check=False,
            timeout=30.0,
        )
        with contextlib.suppress(OSError):
            for child in work.iterdir():
                child.unlink()
            work.rmdir()


def test_inject_user_message_delivers_despite_stalled_submit(
    stalling_claude_pane: tuple[Path, str],
) -> None:
    """The bridge delivery call out-waits a transiently unresponsive TUI and
    the committed draft is submitted once -- not abandoned as undelivered."""
    bridge_dir, socket_path = stalling_claude_pane

    start = time.monotonic()
    inject_user_message(bridge_dir, content=_MESSAGE)
    elapsed = time.monotonic() - start

    # The delivery must actually have out-waited the stall (a fixture whose
    # TUI never stalled would trivially pass) and still land within the ceiling.
    assert _TUI_STALL_S - 2.0 <= elapsed <= _DELIVERY_BOUND_S, elapsed

    # The message left the input box and landed in the transcript, and no
    # re-sent Enter replayed after it once the TUI caught up.
    pane = _settled_pane(socket_path)
    assert "sent: " in pane and _MESSAGE[:20] in pane, pane
    assert "empty enters: 0" in pane, pane


def _settled_pane(socket_path: str) -> str:
    """Capture the fake TUI after any Enter still queued behind the submit has reached it."""
    deadline = time.monotonic() + 3.0
    pane = _capture_pane(socket_path, "claude")
    while time.monotonic() < deadline:
        time.sleep(0.5)
        pane = _capture_pane(socket_path, "claude")
    return pane


@pytest.mark.skipif(
    not Path("/proc/self/fd/0").exists(),
    reason="finding the relay's inner terminal needs /proc",
)
@pytest.mark.parametrize("stalling_claude_pane", [True], indirect=True, ids=["relayed"])
async def test_run_turn_completes_despite_stalled_submit(
    stalling_claude_pane: tuple[Path, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``ClaudeNativeExecutor.run_turn`` completes the turn once a TUI stalled
    past the whole submit window catches up -- it must not report the message
    undelivered or yield the ``ExecutorError`` the runner would surface to the
    web UI as a failed turn."""
    bridge_dir, socket_path = stalling_claude_pane
    executor = ClaudeNativeExecutor(bridge_dir=bridge_dir)

    events = []
    with caplog.at_level("WARNING", logger="omnigent.inner.claude_native_executor"):
        start = time.monotonic()
        async for event in executor.run_turn(
            messages=[{"role": "user", "content": _MESSAGE}],
            tools=[],
            system_prompt="",
            config=None,
        ):
            events.append(event)
        elapsed = time.monotonic() - start

    assert len(events) == 1, events
    assert not isinstance(events[0], ExecutorError), events[0]
    assert isinstance(events[0], TurnComplete), events[0]
    assert _TUI_STALL_S - 2.0 <= elapsed <= _DELIVERY_BOUND_S, elapsed

    messages = [record.getMessage() for record in caplog.records]
    assert not any(
        "failed to deliver message to harness" in message or "not delivered" in message
        for message in messages
    ), messages
    pane = _settled_pane(socket_path)
    assert "sent: " in pane and _MESSAGE[:20] in pane, pane
    assert "empty enters: 0" in pane, pane
