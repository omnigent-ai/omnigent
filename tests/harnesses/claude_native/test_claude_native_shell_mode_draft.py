"""
A shell-mode draft left in Claude Code's input box no longer blocks web input.

Claude Code takes its input box back from ``!`` shell mode on Escape only while
the shell draft is empty; a typed command keeps the box in shell mode. The
bridge stashes such a command with Claude Code's own stash (Ctrl+S), which sets
it aside with its mode, empties the box in chat mode, and returns the command
after the next submit. The fake input box below reproduces that behaviour,
including multi-line edits, of Claude Code 2.1.310 and the stash of 2.1.325.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    inject_slash_command,
    inject_user_message,
    wait_for_input_ready,
    write_tmux_target,
)

_RULE = "──────────────────────────────"
_CTRL_U = "\x1b[117;5u"
_CTRL_K = "\x1b[107;5u"
_CTRL_S = "\x1b[115;5u"


class _InputBox:
    """
    Claude Code's input box as far as shell mode is concerned.

    :param mode: ``"bash"`` for shell mode, ``"prompt"`` for chat input.
    :param draft: Text in the box.
    :param cursor: Cursor offset; ``None`` places it at the end.
    :param box_rows: Optional height cap, showing a hidden-row label above the draft's end.
    """

    def __init__(
        self,
        mode: str,
        draft: str,
        *,
        cursor: int | None = None,
        swallowed_enters: int = 0,
        box_rows: int | None = None,
    ) -> None:
        self.mode = mode
        self.draft = draft
        self.cursor = len(draft) if cursor is None else cursor
        self.swallowed_enters = swallowed_enters
        self.box_rows = box_rows
        self.submitted: list[tuple[str, str]] = []
        # Claude Code's one stash slot: (mode, draft, cursor) set aside by Ctrl+S.
        self.stash: tuple[str, str, int] | None = None
        # A panel drawn over the box until Escape closes it.
        self.overlay: str | None = None

    def paste(self, content: str) -> None:
        # A leading "!" in an empty chat box switches it to shell mode instead of being typed.
        if self.mode == "prompt" and not self.draft and content.startswith("!"):
            self.mode, content = "bash", content[1:]
        self.draft = content
        self.cursor = len(content)

    def pane(self) -> str:
        if self.overlay is not None:
            return self.overlay
        glyph = "!" if self.mode == "bash" else "❯"
        footer = "  ! for shell mode" if self.mode == "bash" else "  ? for shortcuts"
        first, *rest = self.draft.split("\n")
        rows = [f"{glyph} {first}", *(f"  {row}" for row in rest)]
        marker = ["                    \u203a stashed"] if self.stash else []
        opening = _RULE
        if self.box_rows is not None and len(rows) > self.box_rows:
            opening = f"─── ↑ {len(rows) - self.box_rows} more {'─' * 16}"
            rows = rows[-self.box_rows :]
        # Claude Code always draws rows above the box, where the stash marker sits.
        return "\n".join(["⏺ done", *marker, opening, *rows, _RULE, footer]) + "\n"

    def key(self, key: str) -> None:
        if self.overlay is not None:
            if key == "Escape":
                self.overlay = None
            return
        if key in (_CTRL_U, "C-u"):
            # Clears the line; at the start of the line it leaves shell mode.
            if self.cursor == 0:
                self.mode = "prompt"
            else:
                start = self.draft.rfind("\n", 0, self.cursor) + 1
                if start == self.cursor and self.cursor:
                    start -= 1
                self.draft = self.draft[:start] + self.draft[self.cursor :]
                self.cursor = start
        elif key == _CTRL_K:
            end = self.draft.find("\n", self.cursor)
            end = len(self.draft) if end == -1 else end
            if end == self.cursor and end < len(self.draft):
                end += 1
            self.draft = self.draft[: self.cursor] + self.draft[end:]
        elif key == _CTRL_S:
            # Stashes a draft, mode included; on an empty box it returns the stash.
            if self.draft.strip():
                self.stash = (self.mode, self.draft, self.cursor)
                self.mode, self.draft, self.cursor = "prompt", "", 0
            elif self.stash is not None:
                self.mode, self.draft, self.cursor = self.stash
                self.stash = None
        elif key == "Escape":
            # Shell mode ends only with the cursor at the start of an empty draft.
            if self.mode == "bash" and not self.draft:
                self.mode = "prompt"
        elif key == "\x1b[97;5u":
            self.cursor = self.draft.rfind("\n", 0, self.cursor) + 1
        elif key == "Space":
            self.draft = self.draft[: self.cursor] + " " + self.draft[self.cursor :]
            self.cursor += 1
        elif key == "Enter":
            if self.swallowed_enters:
                # An Enter racing the paste burst is taken as part of the paste.
                self.swallowed_enters -= 1
                return
            self.submitted.append((self.mode, self.draft.strip()))
            self.draft = ""
            self.cursor = 0
            if self.stash is not None:
                # Claude Code returns a stashed draft after the submit.
                self.mode, self.draft, self.cursor = self.stash
                self.stash = None


def _patch_tmux(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    box: _InputBox,
    *,
    content: str,
) -> tuple[Path, list[list[str]]]:
    """
    Route the bridge's tmux calls to *box*; a paste deposits *content*.

    :returns: The bridge dir and the recorded tmux argv lists.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.01)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(bridge_dir, socket_path=Path("/tmp/example/tmux.sock"), tmux_target="main")
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=box.pane(), stderr="")
        calls.append(cmd)
        if "paste-buffer" in cmd:
            box.paste(content)
        elif "send-keys" in cmd:
            if "-l" in cmd and cmd[-1].startswith("/"):
                box.draft = cmd[-1]
                box.cursor = len(box.draft)
            else:
                for key in re.findall(r"\x1b\[\d+;5u|[^\x1b]+", cmd[-1]):
                    box.key(key)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    return bridge_dir, calls


def _keys(calls: list[list[str]]) -> list[str]:
    return [cmd[-1] for cmd in calls if "send-keys" in cmd]


def test_a_shell_mode_draft_is_stashed_and_the_message_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A typed shell command is set aside, never run, and returned after the message.

    Escape cannot take the box back from such a command, and clearing it would
    erase what the person typed.
    """
    box = _InputBox("bash", "git status --short")
    bridge_dir, calls = _patch_tmux(monkeypatch, tmp_path, box, content="hello from the web")

    inject_user_message(bridge_dir, content="hello from the web")

    keys = _keys(calls)
    assert "Escape" not in keys, f"Escape cannot clear a shell draft; sent {keys}."
    assert box.submitted == [("prompt", "hello from the web")]
    assert (box.mode, box.draft) == ("bash", "git status --short")


def test_an_empty_shell_mode_box_is_still_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing typed after ``!``, Escape alone hands the box back, as before."""
    box = _InputBox("bash", "")
    bridge_dir, calls = _patch_tmux(monkeypatch, tmp_path, box, content="hi")

    inject_user_message(bridge_dir, content="hi")

    keys = _keys(calls)
    assert keys[0] == "Escape"
    assert _CTRL_U not in keys
    assert box.submitted == [("prompt", "hi")]


@pytest.mark.parametrize("draft", ["one\ntwo\nthree", "\none\ntwo"])
@pytest.mark.parametrize("cursor", [0, 6, None], ids=["start", "middle", "end"])
def test_a_multiline_shell_draft_is_stashed_around_web_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, draft: str, cursor: int | None
) -> None:
    """A multi-line shell draft is never executed, and comes back with its cursor."""
    box = _InputBox("bash", draft, cursor=cursor)
    bridge_dir, _calls = _patch_tmux(monkeypatch, tmp_path, box, content="hello from the web")

    inject_user_message(bridge_dir, content="hello from the web")

    assert box.submitted == [("prompt", "hello from the web")]
    expected_cursor = len(draft) if cursor is None else cursor
    assert (box.mode, box.draft, box.cursor) == ("bash", draft, expected_cursor)


def test_a_settings_command_stashes_a_shell_mode_draft_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``/model`` and ``/effort`` path shares the reclaim, so it is not refused either."""
    box = _InputBox("bash", "ls -la")
    bridge_dir, _calls = _patch_tmux(monkeypatch, tmp_path, box, content="")

    inject_slash_command(bridge_dir, command="/effort high")

    assert box.submitted == [("prompt", "/effort high")]
    assert (box.mode, box.draft) == ("bash", "ls -la")


def test_a_shell_draft_readiness_stashes_behind_a_panel_is_the_deliverys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft that readiness's own panel recovery stashes is the delivery's to return."""
    box = _InputBox("bash", "ls -la")
    box.overlay = "  Keyboard shortcuts\n  Esc to close\n"
    bridge_dir, _calls = _patch_tmux(monkeypatch, tmp_path, box, content="")
    guard = claude_native_bridge._DraftGuard()

    claude_native_bridge._wait_for_claude_prompt_ready(
        "/tmp/example/tmux.sock", "main", timeout_s=5.0, bridge_dir=bridge_dir, guard=guard
    )

    assert guard.stashed is True
    assert box.stash == ("bash", "ls -la", 6)
    claude_native_bridge._put_draft_back("/tmp/example/tmux.sock", "main", guard=guard, needle="")
    assert (box.mode, box.draft, box.stash) == ("bash", "ls -la", None)


def test_waiting_for_the_input_box_leaves_a_shell_draft_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A readiness check before a model switch returns the shell draft it stashed."""
    box = _InputBox("bash", "ls -la")
    bridge_dir, _calls = _patch_tmux(monkeypatch, tmp_path, box, content="")

    wait_for_input_ready(bridge_dir, ready_timeout_s=5.0)

    assert box.submitted == []
    assert (box.mode, box.draft, box.stash) == ("bash", "ls -la", None)


@pytest.mark.parametrize(
    ("row", "footer", "expected"),
    [
        ("! git status", "  ! for shell mode", True),
        ("!\xa0git status", "  ! for shell mode", True),
        ("!", "  ! for shell mode", False),
        ("❯ git status", "  ? for shortcuts", False),
    ],
    ids=["shell-draft", "nbsp-after-glyph", "empty-shell-box", "chat-draft"],
)
@pytest.mark.parametrize("stale_frame", [False, True], ids=["complete", "clipped-after-old-frame"])
def test_shell_mode_draft(row: str, footer: str, expected: bool, stale_frame: bool) -> None:
    """Only a shell-mode row carrying a command counts as a shell draft."""
    pane = (
        f"{_RULE}\n❯ previous message\n{_RULE}\n{row}\n  continuation\n"
        if stale_frame
        else f"{_RULE}\n{row}\n{_RULE}\n{footer}\n"
    )
    if stale_frame and row == "!":
        expected = True
    assert claude_native_bridge._shell_mode_draft(pane) is expected


def test_a_shell_command_sent_from_the_web_is_verified_and_resubmitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A ``!``-led web message is seen in the shell-mode box, so a swallowed Enter is retried.

    The draft was looked for only after a ``❯`` glyph, so a shell command was
    always submitted blind and a swallowed Enter left it unsent in the box.
    """
    monkeypatch.setattr(claude_native_bridge, "_SUBMIT_RETRY_INTERVAL_S", 0.01)
    monkeypatch.setattr(claude_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.2)
    box = _InputBox("prompt", "", swallowed_enters=1)
    bridge_dir, _calls = _patch_tmux(monkeypatch, tmp_path, box, content="!git status --short")

    inject_user_message(bridge_dir, content="!git status --short")

    assert box.submitted == [("bash", "git status --short")]


@pytest.mark.parametrize(
    ("row", "needle", "expected"),
    [
        ("! git status --short", "!git status --short", True),
        ("!", "!git status --short", False),
        ("! ls -la", "!git status --short", False),
    ],
    ids=["shell-draft", "empty-shell-box", "other-shell-command"],
)
def test_draft_in_input_box_reads_a_shell_mode_box(row: str, needle: str, expected: bool) -> None:
    """The draft's leading ``!`` became the box's glyph, so it is matched without it."""
    pane = f"{_RULE}\n❯ earlier message\n{_RULE}\n{_RULE}\n{row}\n{_RULE}\n  ! for shell mode\n"
    assert claude_native_bridge._draft_in_input_box(pane, needle) is expected


def test_shell_mode_draft_ignores_a_pane_without_an_input_box() -> None:
    """An overlay over the box (no composer row) is left to the Escape path."""
    assert claude_native_bridge._shell_mode_draft("  Search prompts: git\n") is False
