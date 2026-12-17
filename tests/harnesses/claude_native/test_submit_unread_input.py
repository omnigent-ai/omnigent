"""A submit Enter Claude Code has not read yet is waited out, never re-sent."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from omnigent._platform import IS_WINDOWS
from omnigent.harnesses.claude_native import bridge, delivery_diagnostics
from tests.harnesses.claude_native.test_claude_native_bridge import _composer_pane

_DRAFT = "deliver me after the stall"


@pytest.mark.skipif(IS_WINDOWS, reason="needs a POSIX pty")
def test_unread_input_bytes_counts_keystrokes_the_program_has_not_read() -> None:
    import tty  # POSIX-only: importing it at module scope breaks collection on Windows

    outer_controller, outer = os.openpty()
    inner_controller, inner = os.openpty()
    try:
        # Raw mode, as Claude Code puts its terminal in: reads are not line-buffered.
        tty.setraw(outer)
        tty.setraw(inner)
        # A relay drains the pane's terminal into an inner one that Claude reads.
        ttys = (os.ttyname(outer), os.ttyname(inner), "/dev/no-such-terminal")
        assert bridge._unread_input_bytes(ttys) == 0
        os.write(outer_controller, b"\r")
        os.write(inner_controller, b"\r\r")
        # The kernel moves bytes to a follower's input queue asynchronously.
        deadline = time.monotonic() + 2.0
        while bridge._unread_input_bytes(ttys) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bridge._unread_input_bytes(ttys) == 3
        os.read(outer, 1)
        assert bridge._unread_input_bytes(ttys) == 2
        os.read(inner, 2)
        assert bridge._unread_input_bytes(ttys) == 0
    finally:
        for descriptor in (outer_controller, outer, inner_controller, inner):
            os.close(descriptor)
    assert bridge._unread_input_bytes(()) == 0


@pytest.mark.parametrize(
    "stall_s,clears_s,probe_gap_s,outcome",
    [
        (60.0, 60.0, 0.0, "accepted"),
        (60.0, 60.0, 25.0, "accepted"),
        (None, None, 0.0, "unread"),
        (119.5, 121.0, 0.0, "unread"),
        (25.0, 26.0, 25.0, "accepted"),
        (40.0, 40.0, 0.0, "accepted-after-blank-captures"),
        (30.0, None, 0.0, "not-accepted"),
    ],
    ids=[
        "recovers",
        "recovers-after-a-scheduling-gap",
        "never-reads",
        "reads-just-before-the-ceiling",
        "consumed-during-a-scheduling-gap",
        "unread-then-blank-captures",
        "reads-but-keeps-the-draft",
    ],
)
def test_unread_submit_enter_extends_the_wait_without_more_enters(
    monkeypatch: pytest.MonkeyPatch,
    stall_s: float | None,
    clears_s: float | None,
    probe_gap_s: float,
    outcome: str,
) -> None:
    elapsed = 0.0
    enter_times: list[float] = []
    probes = 0

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def stalled() -> bool:
        return stall_s is None or elapsed < stall_s

    def unread_input_bytes(_ttys: tuple[str, ...]) -> int:
        # A starved worker can lose the CPU inside a probe, not only in sleep().
        nonlocal elapsed, probes
        probes += 1
        if probes == 2:
            elapsed += probe_gap_s
        return 1 if stalled() else 0

    def run_tmux(_socket: str, *args: str) -> None:
        if args[-1] == "Enter":
            enter_times.append(elapsed)

    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    monkeypatch.setattr(delivery_diagnostics, "time", bridge.time)
    monkeypatch.setattr(bridge, "_run_tmux", run_tmux)
    monkeypatch.setattr(bridge, "_pane_input_ttys", lambda *_args: ("/dev/pts/fake",))
    monkeypatch.setattr(bridge, "_unread_input_bytes", unread_input_bytes)

    def capture_pane(*_args: object) -> str:
        if outcome == "accepted-after-blank-captures" and 5.0 <= elapsed < 35.0:
            # Capture fails (an empty read) for 30 s after unread input was seen.
            return ""
        return _composer_pane(_DRAFT if clears_s is None or elapsed < clears_s else "")

    monkeypatch.setattr(bridge, "_capture_pane", capture_pane)
    verify = lambda: bridge._verify_submit_accepted(  # noqa: E731
        "/unused/socket", "main", needle=_DRAFT, what="submitted message"
    )

    if outcome.startswith("accepted"):
        assert verify() is True
        assert elapsed == pytest.approx(clears_s, abs=1.0)
    elif outcome == "unread":
        # Reaching the ceiling after unread input stays ambiguous, never "not delivered".
        with pytest.raises(bridge.ClaudeInputUnread, match="may run when Claude recovers"):
            verify()
        assert elapsed == pytest.approx(bridge._SUBMIT_UNREAD_INPUT_TIMEOUT_S, abs=1.0)
    else:
        # Once Claude reads the Enter but keeps the draft, the 20 s window resumes.
        assert verify() is False
        assert elapsed == pytest.approx(stall_s + bridge._SUBMIT_VERIFY_TIMEOUT_S, abs=1.5)
    if outcome == "not-accepted":
        # Retries resume only after the repaint grace that follows the drained queue.
        assert enter_times and enter_times[0] >= stall_s + bridge._SUBMIT_RETRY_INTERVAL_S
    else:
        # The first submit Enter was queued until Claude read it, so none was re-sent.
        assert enter_times == []
