"""cursor-native injection must not submit into a pending tool-approval prompt."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import pytest

from omnigent.harnesses.cursor_native import bridge
from omnigent.harnesses.cursor_native.bridge import (
    CursorApprovalPendingError,
    _approval_prompt_pending,
    _draft_needles,
    inject_user_message,
    write_tmux_target,
)

RUN_GATE = """
  $ rm -rf build
  Run this command?
  → Run (once) (y)
    Run Everything (shift+tab)
    Skip (esc or n)
"""
DELETE_GATE = """
  Delete this file?
  → Delete (y)
    Keep (n)
"""
WRITE_GATE = """
  Write to this file?
  in src/app.py
  → Proceed (y)
    Reject & propose changes (esc or n or p)
    Add Write(src/app.py) to allowlist? (tab)
    Run Everything (shift+tab)
"""
IDLE_PLACEHOLDER = "Plan, search, build anything"
# Cursor's footer: drawn under the composer, never under an approval prompt.
FOOTER = "  Auto · 12%\n  ~/repo · main\n"


class _FakeCursor:
    """A scripted cursor-agent behind the tmux boundary.

    The pane is the transcript, then either the approval prompt (which replaces the
    composer and its footer) or the composer showing its draft or idle placeholder over
    the footer, laid out as cursor-agent draws them in tmux. Only tmux itself is faked,
    so the bridge's own settle, clear and paste logic runs as in production.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, transcript: str = "") -> None:
        self.transcript = transcript
        self.gate: str | None = None
        self.draft = ""
        self.submitted: list[str] = []
        self.sent: list[tuple[str, ...]] = []
        self.readable = True
        # Indices of captures that fail (tmux returns nothing).
        self.failed_captures: set[int] = set()
        self.captures = 0
        self.on_paste: Callable[[], None] | None = None
        self._buffer = ""
        monkeypatch.setattr(bridge, "_capture_pane", self._capture)
        monkeypatch.setattr(bridge, "_run_tmux", self._run)
        # tmux has-session; the pane is alive for the whole test.
        monkeypatch.setattr(bridge, "_session_alive", lambda *args, **kwargs: True)
        monkeypatch.setattr(bridge, "_POLL_INTERVAL_S", 0.001)
        monkeypatch.setattr(bridge, "_PASTE_SETTLE_S", 0)
        monkeypatch.setattr(bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.05)
        monkeypatch.setattr(bridge, "_WITHHELD_DRAFTS", {})

    def screen(self) -> str:
        if self.gate is not None:
            return self.transcript + self.gate
        rows = self.draft.splitlines() or [IDLE_PLACEHOLDER]
        composer = f"  → {rows[0]}\n" + "".join(f"    {row}\n" for row in rows[1:])
        return f"{self.transcript}\n\n{composer}\n{FOOTER}"

    def _capture(self, socket_path: str, tmux_target: str) -> str:
        index = self.captures
        self.captures += 1
        return self.screen() if self.readable and index not in self.failed_captures else ""

    def _run(self, socket_path: str, *args: str) -> None:
        self.sent.append(args)
        if args[0] == "load-buffer":
            self._buffer = Path(args[-1]).read_bytes().decode().replace("\r", "\n").rstrip("\n")
        elif args[0] == "paste-buffer":
            if self.gate is None:
                self.draft += self._buffer
            if self.on_paste is not None:
                self.on_paste()
        elif args[0] == "send-keys" and args[-1] == "BSpace" and self.gate is None:
            self.draft = ""
        elif args[0] == "send-keys" and args[-1] == "Enter" and self.gate is None:
            self.submitted.append(self.draft)
            self.transcript += f"\n  {self.draft}\n"
            self.draft = ""

    def sent_keys(self) -> list[str]:
        return [args[-1] for args in self.sent if args[0] == "send-keys"]

    def pasted(self) -> bool:
        return any(args[0] == "paste-buffer" for args in self.sent)


def _inject(tmp_path: Path, content: str = "hello there", *, timeout_s: float = 0.1) -> None:
    write_tmux_target(tmp_path, socket_path=tmp_path / "tmux.sock", tmux_target="cursor:0")
    inject_user_message(tmp_path, content=content, timeout_s=timeout_s)


@pytest.mark.parametrize(
    "gate", [RUN_GATE, DELETE_GATE, WRITE_GATE], ids=["run", "delete", "write"]
)
def test_nothing_is_typed_while_an_approval_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    cursor = _FakeCursor(monkeypatch, transcript="  ⬢ Cleaning up.\n")
    cursor.gate = gate

    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path)
    assert cursor.sent == []


def test_enter_is_withheld_when_the_approval_opens_after_the_paste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "gate", RUN_GATE)

    with pytest.raises(CursorApprovalPendingError, match="was not sent"):
        _inject(tmp_path)
    assert cursor.pasted()
    assert "Enter" not in cursor.sent_keys()


@pytest.mark.parametrize(
    ("gate", "content"), [(RUN_GATE, "Skip"), (DELETE_GATE, "Keep")], ids=["skip", "keep"]
)
def test_enter_is_withheld_for_a_message_that_names_the_prompts_decline_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate: str, content: str
) -> None:
    # The message's text is on the prompt's decline row, which must still read as the prompt.
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "gate", gate)

    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, content)
    assert "Enter" not in cursor.sent_keys()


def test_message_is_submitted_when_the_composer_is_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _FakeCursor(monkeypatch, transcript="  ⬢ Done.\n")

    _inject(tmp_path)
    assert cursor.submitted == ["hello there"]


@pytest.mark.parametrize(
    "content",
    [
        "Reply (y/n) when you are done",
        "Plot np.log(y) against x",
        "Is this (y)?\nAnswer with (n) if not",
    ],
)
def test_message_text_that_looks_like_a_key_hint_is_submitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    cursor = _FakeCursor(monkeypatch, transcript="  ⬢ Done.\n")

    _inject(tmp_path, content)
    assert cursor.submitted == [content]


@pytest.mark.parametrize(
    "transcript",
    [
        "  src/model.py\n  +    return np.log(y)\n",
        "  $ ./install.sh\n  Overwrite existing config? (y/N)\n",
        RUN_GATE + "  ⬢ Ran rm -rf build\n",
        RUN_GATE,
        DELETE_GATE,
    ],
    ids=["diff", "shell-prompt", "answered-gate", "answered-gate-last", "answered-delete-gate"],
)
def test_follow_up_under_key_hints_in_the_transcript_is_submitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transcript: str
) -> None:
    cursor = _FakeCursor(monkeypatch, transcript=transcript)

    _inject(tmp_path, "and now run the tests")
    assert cursor.submitted == ["and now run the tests"]


def test_a_filled_composer_under_an_answered_gate_is_not_a_prompt() -> None:
    composer = RUN_GATE + "\n  → and now run the tests\n\n"

    assert _approval_prompt_pending(composer + FOOTER) is False
    after_output = RUN_GATE + "  ⬢ Ran rm -rf build\n\n  → and now run the tests\n"
    assert (
        _approval_prompt_pending(after_output, draft_needles=("and now run the tests",)) is False
    )
    # Without the footer, a row right under the prompt's options may be the prompt's own, so
    # even a known draft there is not taken for the composer.
    assert _approval_prompt_pending(composer, draft_needles=("and now run the tests",)) is True
    assert _approval_prompt_pending(composer) is True


def test_the_last_line_of_a_multiline_draft_marks_the_composer_without_a_footer() -> None:
    content = "first line of the draft\nsecond line\nthird line of the draft"
    # Only the end of the draft is still visible; there is no footer to recognise.
    pane = RUN_GATE + "  ⬢ Ran it.\n\n" + "    third line of the draft\n"

    assert _approval_prompt_pending(pane, draft_needles=_draft_needles(content)) is False
    assert _approval_prompt_pending(pane) is True


def test_a_short_withheld_draft_does_not_skip_the_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A short needle appears in unrelated text; it must not end the wait for the input box.
    pane = "  Trust this workspace?\n  Choose ok to continue\n"
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(bridge, "_capture_pane", lambda *args: pane)
    monkeypatch.setattr(bridge, "_run_tmux", lambda socket_path, *args: sent.append(args))
    monkeypatch.setattr(bridge, "_POLL_INTERVAL_S", 0.001)

    bridge._settle_pane("sock", "cursor:0", timeout_s=0.05, draft_needles=("ok",))
    assert ("send-keys", "-t", "cursor:0", "a") in sent


@pytest.mark.parametrize(
    "below",
    [
        "",
        "  ctrl+r to review changed files\n",
        "  Unknown command: /deploy\n  Run /help to list all commands.\n",
        "  Auto · 12%\n",
        "  ~/repo · main\n",
    ],
    ids=[
        "nothing",
        "changed-files-hint",
        "command-output",
        "status-row-only",
        "workspace-row-only",
    ],
)
@pytest.mark.parametrize(
    "gate", [RUN_GATE, DELETE_GATE, WRITE_GATE], ids=["run", "delete", "write"]
)
def test_a_live_prompt_without_the_composer_below_it_is_pending(gate: str, below: str) -> None:
    # The footer of the composer the prompt replaced is scrollback above it.
    pane = "  ⬢ Done.\n\n  → run the build\n\n" + FOOTER + gate + below

    assert _approval_prompt_pending(pane, draft_needles=("run the build",)) is True


def test_a_foreign_draft_under_an_answered_gate_is_cleared_and_the_message_submitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A draft this bridge did not paste, e.g. the prompt cursor restores after a cancelled turn.
    cursor = _FakeCursor(monkeypatch, transcript=RUN_GATE + "  ⬢ Ran rm -rf build\n")
    cursor.draft = "the prompt of the cancelled turn"

    started = time.monotonic()
    _inject(tmp_path, "and now run the tests", timeout_s=5)
    assert time.monotonic() - started < 4, "the foreign draft should not stall the settle"
    assert cursor.submitted == ["and now run the tests"]


@pytest.mark.parametrize(
    "content",
    ["Answer yes (y) or no (n)", "Pick one:\napprove (y)\nreject (n)"],
    ids=["one-line", "option-list"],
)
def test_message_text_with_both_key_hints_is_submitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    cursor = _FakeCursor(monkeypatch, transcript="  ⬢ Done.\n")

    _inject(tmp_path, content)
    assert cursor.submitted == [content]


def test_a_message_with_both_key_hints_is_submitted_after_it_was_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = "Answer yes (y) or no (n)"
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "gate", RUN_GATE)
    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, content)
    cursor.on_paste = None
    cursor.transcript += RUN_GATE
    cursor.gate = None

    _inject(tmp_path, content)
    assert cursor.submitted == [content]


def test_a_gate_still_open_after_a_message_with_the_same_text_is_pending() -> None:
    # The transcript copy of the message is above the prompt, not below it.
    pane = "  and now run the tests\n  ⬢ Running.\n" + RUN_GATE

    assert _approval_prompt_pending(pane, draft_needles=("and now run the tests",)) is True


def test_a_send_after_a_withheld_message_clears_the_draft_and_submits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "gate", RUN_GATE)
    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, "first message")
    # Someone answers the prompt; the composer comes back holding the unsent draft.
    cursor.on_paste = None
    cursor.transcript += RUN_GATE
    cursor.gate = None
    assert cursor.draft == "first message"

    started = time.monotonic()
    _inject(tmp_path, "second message", timeout_s=5)
    assert time.monotonic() - started < 4, "the leftover draft should not stall the settle"
    assert cursor.submitted == ["second message"]


def test_a_send_while_the_withheld_messages_prompt_is_still_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "gate", RUN_GATE)
    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, "first message")
    cursor.sent.clear()

    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, "second message")
    assert cursor.sent == []


def test_an_unreadable_pane_is_not_typed_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _FakeCursor(monkeypatch)
    cursor.readable = False

    with pytest.raises(RuntimeError, match="could not be read"):
        _inject(tmp_path)
    assert cursor.sent == []


@pytest.mark.parametrize("failures", [{1}, {1, 2}], ids=["one", "two"])
def test_a_failed_capture_at_the_check_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failures: set[int]
) -> None:
    cursor = _FakeCursor(monkeypatch, transcript="  ⬢ Done.\n")
    # Capture 0 is the settle, which sees the placeholder; capture 1 is the check.
    cursor.failed_captures = failures

    _inject(tmp_path)
    assert cursor.submitted == ["hello there"]


def test_enter_is_withheld_when_the_pane_turns_unreadable_after_the_paste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "readable", False)

    with pytest.raises(RuntimeError, match="could not be read"):
        _inject(tmp_path)
    assert cursor.pasted()
    assert "Enter" not in cursor.sent_keys()
    # Once the pane reads again, a different message replaces the withheld draft.
    cursor.on_paste = None
    cursor.readable = True

    _inject(tmp_path, "second message")
    assert cursor.submitted == ["second message"]


def test_an_accept_hint_far_up_the_scrollback_does_not_block() -> None:
    pane = RUN_GATE + "\n".join(f"  output line {i}" for i in range(40))

    assert _approval_prompt_pending(pane) is False
    assert _approval_prompt_pending("") is False


@pytest.mark.parametrize(
    "content",
    ["Run Everything (shift+tab)", "Add Write(src/app.py) to allowlist? (tab)"],
    ids=["run-all", "allowlist"],
)
def test_enter_is_withheld_for_a_message_that_matches_an_option_row_below_the_decline_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    # The Write prompt draws options under its decline row; one of them showing the message's
    # text is still the prompt, not the composer.
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "gate", WRITE_GATE)

    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, content)
    assert "Enter" not in cursor.sent_keys()
    # The withheld draft's needles still don't read the open prompt as the composer.
    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, "and now run the tests")
    assert "Enter" not in cursor.sent_keys()


@pytest.mark.parametrize("content", ["ok", "y", "yes"])
def test_a_short_draft_under_an_answered_gate_without_a_footer_is_not_a_prompt(
    content: str,
) -> None:
    pane = RUN_GATE + "  ⬢ Ran it.\n\n" + f"  → {content}\n"

    assert _approval_prompt_pending(pane, draft_needles=_draft_needles(content)) is False


WRITE_GATE_HELP = WRITE_GATE + "  Use the arrow keys to choose, then press enter\n"


@pytest.mark.parametrize(
    "content",
    [
        "arrow keys",
        "Use the arrow keys to choose",
        "ok, then press enter",
        "Use the arrow keys to choose, then press enter",
    ],
    ids=["middle", "prefix", "suffix", "whole-row"],
)
def test_enter_is_withheld_for_a_message_that_matches_part_of_a_prompt_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    # A prompt row containing the message's text is still the prompt, not the composer.
    cursor = _FakeCursor(monkeypatch)
    cursor.on_paste = lambda: setattr(cursor, "gate", WRITE_GATE_HELP)

    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path, content)
    assert "Enter" not in cursor.sent_keys()
    assert cursor.submitted == []


def test_placeholder_text_in_a_prompt_option_does_not_read_as_the_composer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _FakeCursor(monkeypatch, transcript="  ⬢ Cleaning up.\n")
    cursor.gate = WRITE_GATE.replace(
        "Add Write(src/app.py) to allowlist? (tab)",
        "Add Write(Add a follow-up) to allowlist? (tab)",
    )

    with pytest.raises(CursorApprovalPendingError):
        _inject(tmp_path)
    assert cursor.sent == []


@pytest.mark.parametrize("content", ["ok", "y", "n"])
def test_a_short_draft_does_not_match_rows_of_a_live_prompt(content: str) -> None:
    pane = "  ⬢ Cleaning up.\n" + WRITE_GATE_HELP

    assert _approval_prompt_pending(pane, draft_needles=_draft_needles(content)) is True
