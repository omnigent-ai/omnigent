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
    controller, follower = os.openpty()
    try:
        follower_path = os.ttyname(follower)
        assert bridge._unread_input_bytes(follower_path) == 0
        os.write(controller, b"\r")
        # The kernel moves the byte to the follower's input queue asynchronously.
        deadline = time.monotonic() + 2.0
        while bridge._unread_input_bytes(follower_path) == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bridge._unread_input_bytes(follower_path) == 1
        os.read(follower, 1)
        assert bridge._unread_input_bytes(follower_path) == 0
    finally:
        os.close(controller)
        os.close(follower)
    assert bridge._unread_input_bytes(None) == 0
    assert bridge._unread_input_bytes("/dev/no-such-terminal") == 0


@pytest.mark.parametrize(
    "stall_s,clears_s",
    [(60.0, 60.0), (None, None), (119.5, 121.0)],
    ids=["recovers", "never-reads", "reads-just-before-the-ceiling"],
)
def test_unread_submit_enter_extends_the_wait_without_more_enters(
    monkeypatch: pytest.MonkeyPatch, stall_s: float | None, clears_s: float | None
) -> None:
    elapsed = 0.0
    enters = 0

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def stalled() -> bool:
        return stall_s is None or elapsed < stall_s

    def draft_visible() -> bool:
        return clears_s is None or elapsed < clears_s

    def run_tmux(_socket: str, *args: str) -> None:
        nonlocal enters
        enters += args[-1] == "Enter"

    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    monkeypatch.setattr(delivery_diagnostics, "time", bridge.time)
    monkeypatch.setattr(bridge, "_run_tmux", run_tmux)
    monkeypatch.setattr(bridge, "_pane_tty", lambda *_args: "/dev/pts/fake")
    monkeypatch.setattr(bridge, "_unread_input_bytes", lambda _tty: 1 if stalled() else 0)
    monkeypatch.setattr(
        bridge, "_capture_pane", lambda *_args: _composer_pane(_DRAFT if draft_visible() else "")
    )
    verify = lambda: bridge._verify_submit_accepted(  # noqa: E731
        "/unused/socket", "main", needle=_DRAFT, what="submitted message"
    )

    if clears_s is not None and clears_s <= bridge._SUBMIT_UNREAD_INPUT_TIMEOUT_S:
        assert verify() is True
        assert elapsed == pytest.approx(clears_s, abs=1.0)
    else:
        # Reaching the ceiling after unread input stays ambiguous, never "not delivered".
        with pytest.raises(bridge.ClaudeInputUnread, match="may run when Claude recovers"):
            verify()
        assert elapsed == pytest.approx(bridge._SUBMIT_UNREAD_INPUT_TIMEOUT_S, abs=1.0)
    # The first submit Enter was queued until Claude read it, so none was re-sent.
    assert enters == 0
