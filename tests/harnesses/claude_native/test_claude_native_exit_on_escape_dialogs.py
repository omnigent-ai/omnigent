"""
The input-box reclaim never presses Escape on a dialog that Escape would quit.

On Claude Code 2.1.299, Escape on the startup "Settings Error" dialog exits
with status 1 and on the folder-trust question with status 0, although both
advertise "Esc to cancel". Claude Code 2.1.326 adds an added-directory trust
question for ``--add-dir`` whose Escape also exits with status 1. A web message
that arrived while one was up used to send that Escape and kill the session's
Claude Code. The panes below are those dialogs as Claude Code draws them, with
a generic path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    ClaudeAddDirectoryPrompt,
    ClaudeTerminalDialog,
    inject_slash_command,
    inject_user_message,
    write_tmux_target,
)

_RULE = "─" * 100
_SETTINGS_ERROR = f"""\
{_RULE}
  Settings Error
  /home/someone/.claude/settings.json
   └ Invalid or malformed JSON
  Files with errors are skipped entirely, not just the invalid settings.
  ❯ 1. Fix with Claude
    2. Exit and fix manually
    3. Continue without these settings
  Enter to confirm · Esc to cancel
"""
_FOLDER_TRUST = f"""\
{_RULE}
 Accessing workspace:
 /home/someone/project
 Quick safety check: Is this a project you created or one you trust? (Like your own code, a
 well-known open source project, or work from your team). If not, take a moment to review what's in
 this folder first.
 Claude Code'll be able to read, edit, and execute files here.
 Security guide
 ❯ No, exit
   Yes, I trust this folder
 Enter to confirm · Esc to cancel
"""
_ADDED_DIRECTORY_TRUST = f"""\
{_RULE}
 Adding a new directory:
 /tmp/omnigent-1000/claude-native/0123456789abcdef0123456789abcdef/agent-skills
 This session hasn't worked here before. Is this a directory you created or one you trust?
 Claude Code'll be able to read, edit, and execute files here. Its skills, commands, and agents
 load and can run commands, and so can the git settings of its repository. Your answer holds for
 this session. Starting Claude Code in this directory and trusting it there lasts, and covers its
 whole repository or everything below it.
 Security guide
 ❯ No, exit
   Yes, add it
 Enter to confirm · Esc to cancel
"""
# The variant a session met mid-conversation: "No" keeps Claude Code running.
_ADDED_DIRECTORY_QUESTION = f"""\
{_RULE}
 Adding a new directory:
 /tmp
 This session hasn't worked here before. Is this a directory you created or one you trust?
 Claude Code'll be able to read, edit, and execute files here.
 Security guide
 ❯ No, start without it
   Yes, add it
 enter to confirm · esc to exit
"""
_SETTINGS_WARNING = f"""\
{_RULE}
  Settings Warning
  /home/someone/.claude/settings.json
   └ permissions.allow: Invalid permission rule "mcp__*" was skipped
  The values listed above were skipped; the rest of the file is in effect.
  ❯ 1. Continue
    2. Fix with Claude
    3. Exit and fix manually
  Enter to confirm · Esc to cancel
"""


def _short_trust_prompt(subject: str) -> str:
    """Claude Code 2.1.353 asks about the repository when started in a subdirectory."""
    return f"""\
{_RULE}
 Trust this {subject}?
 /home/someone/project
 Files here can run code without asking. Learn more
 ❯ No, exit
   Yes, I trust this {subject}
 enter to confirm · esc to cancel
"""


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now


@pytest.fixture
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "time", _Clock())
    monkeypatch.setattr(
        claude_native_bridge,
        "_claude_pane_state",
        lambda *_args: claude_native_bridge._ClaudePaneState(alive=True),
    )
    path = tmp_path / "bridge"
    write_tmux_target(path, socket_path=Path("/tmp/example/tmux.sock"), tmux_target="main")
    return path


def _show(monkeypatch: pytest.MonkeyPatch, pane: str) -> list[tuple[str, ...]]:
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", lambda *_args, **_kw: pane)
    monkeypatch.setattr(claude_native_bridge, "_run_tmux", lambda _sock, *args: sent.append(args))
    return sent


@pytest.mark.parametrize(
    "pane",
    [_SETTINGS_ERROR, _FOLDER_TRUST, _ADDED_DIRECTORY_TRUST],
    ids=["settings-error", "folder-trust", "added-directory-trust"],
)
def test_the_reclaim_leaves_a_dialog_escape_would_quit(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch, pane: str
) -> None:
    """No key reaches the pane; the dialog is handed back as an overlay."""
    sent = _show(monkeypatch, pane)

    surface = claude_native_bridge._restore_occupied_input(
        "/tmp/example/tmux.sock", "main", bridge_dir=bridge_dir
    )

    assert surface == claude_native_bridge._OVERLAY_SURFACE
    assert sent == [], f"Escape would quit Claude Code here; sent {sent}."


def test_a_settings_warning_is_still_dismissed(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Escape on the settings warning continues into the session, so it is still sent."""
    sent = _show(monkeypatch, _SETTINGS_WARNING)

    claude_native_bridge._restore_occupied_input(
        "/tmp/example/tmux.sock", "main", bridge_dir=bridge_dir
    )

    assert [args[-1] for args in sent] == ["Escape", "Escape"]


@pytest.mark.parametrize(
    "pane",
    [
        pytest.param(_SETTINGS_ERROR, id="settings-error"),
        pytest.param(_FOLDER_TRUST, id="folder-trust"),
        pytest.param(_ADDED_DIRECTORY_TRUST, id="added-directory-trust"),
        pytest.param(_short_trust_prompt("folder"), id="short-folder-trust"),
        pytest.param(_short_trust_prompt("repository"), id="repository-trust"),
    ],
)
def test_a_message_behind_such_a_dialog_is_reported_not_escaped(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch, pane: str
) -> None:
    """
    The message is refused with the dialog's name and Claude Code keeps running.

    On main the reclaim's Escape quit Claude Code, and the readiness gate then
    timed out on an empty pane after about a second.
    """
    sent = _show(monkeypatch, pane)

    with pytest.raises(
        ClaudeTerminalDialog, match="waiting for an answer in its terminal"
    ) as refused:
        inject_user_message(bridge_dir, content="hello from the web")

    assert sent == []
    # Only the add-directory question gets its own guidance.
    assert isinstance(refused.value, ClaudeAddDirectoryPrompt) is (pane is _ADDED_DIRECTORY_TRUST)


def test_a_settings_command_behind_such_a_dialog_is_refused_without_a_key(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _show(monkeypatch, _SETTINGS_ERROR)

    # The command waits for the prompt like a message, so the readiness gate names the dialog.
    with pytest.raises(
        ClaudeTerminalDialog, match=r"waiting for an answer in its terminal \(Settings Error\)"
    ):
        inject_slash_command(bridge_dir, command="/effort high")

    assert sent == []


@pytest.mark.parametrize(
    ("pane", "expected"),
    [
        (_SETTINGS_ERROR, True),
        (_FOLDER_TRUST, True),
        (_ADDED_DIRECTORY_TRUST, True),
        (_SETTINGS_WARNING, False),
        ("", False),
    ],
    ids=["settings-error", "folder-trust", "added-directory-trust", "settings-warning", "empty"],
)
def test_escape_quits_claude(pane: str, expected: bool) -> None:
    assert claude_native_bridge._escape_quits_claude(pane) is expected


@pytest.mark.parametrize(
    ("pane", "directory", "options", "sent_once_answered"),
    [
        pytest.param(
            _ADDED_DIRECTORY_QUESTION,
            "/tmp",
            ("No, start without it", "Yes, add it"),
            "sent once you answer.",
            id="start-without-it",
        ),
        pytest.param(
            _ADDED_DIRECTORY_QUESTION.replace(" ❯ No,", "   No,").replace("   Yes,", " ❯ Yes,"),
            "/tmp",
            ("No, start without it", "Yes, add it"),
            "sent once you answer.",
            id="second-selected",
        ),
        pytest.param(
            _ADDED_DIRECTORY_QUESTION.replace(":\n /tmp\n", ":\t /tmp\n"),
            "/tmp",
            ("No, start without it", "Yes, add it"),
            "sent once you answer.",
            id="directory-on-headline-row",
        ),
        pytest.param(
            _ADDED_DIRECTORY_TRUST,
            "/tmp/omnigent-1000/claude-native/0123456789abcdef0123456789abcdef/agent-skills",
            ("No, exit", "Yes, add it"),
            'sent once you answer, unless "No, exit" quits Claude Code.',
            id="exit",
        ),
    ],
)
def test_a_message_behind_the_add_directory_question_names_it(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    pane: str,
    directory: str,
    options: tuple[str, ...],
    sent_once_answered: str,
) -> None:
    """The refusal names the directory and choices so the person can answer; no key is sent."""
    sent = _show(monkeypatch, pane)

    with pytest.raises(ClaudeAddDirectoryPrompt) as refused:
        inject_user_message(bridge_dir, content="hello from the web")

    assert sent == []
    refusal = refused.value
    assert refusal.awaits_answer is True
    assert refusal.code == "claude_terminal_dialog_open"
    assert (refusal.directory, refusal.options) == (directory, options)
    assert refusal.title == f"Claude Code is asking whether to add {directory}"
    assert f'choose "{options[0]}" or "{options[1]}"' in refusal.remediation
    assert directory in refusal.waiting_message
    assert "won't answer for you" in refusal.waiting_message
    assert refusal.waiting_message.endswith(sent_once_answered)
    assert "waiting for an answer in its terminal (Adding a new directory:" in str(refusal)


def test_an_add_directory_question_handed_back_as_an_overlay_is_named(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A frame drawn before the question's selected row still ends in the named refusal.

    The gate reads that frame as a dismissible overlay; the reclaim then sees the
    question and hands it back without a key, so the gate must not fail the turn
    with "occupied by an overlay ... dismiss it, then retry".
    """
    before_selection = _ADDED_DIRECTORY_QUESTION.replace("❯", " ")
    frames = iter([before_selection])
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        claude_native_bridge,
        "_capture_pane",
        lambda *_args, **_kw: next(frames, _ADDED_DIRECTORY_QUESTION),
    )
    monkeypatch.setattr(claude_native_bridge, "_run_tmux", lambda _sock, *args: sent.append(args))

    with pytest.raises(ClaudeAddDirectoryPrompt) as refused:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock", "main", timeout_s=5.0, bridge_dir=bridge_dir
        )

    assert refused.value.directory == "/tmp"
    assert refused.value.options == ("No, start without it", "Yes, add it")
    assert sent == []
