"""Delivery into a Claude terminal whose footer holds focus or shows a background agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    ClaudeInputBoxOccupied,
    claude_pane_ready,
    inject_user_message,
    write_tmux_target,
)

_CLEAR_ONE_ROW_COMPOSER = "\x1b[107;5u" * 2 + "\x1b[117;5u" * 2
_AGENTS = ("main", "general-purpose", "general-purpose")
_RULE = "─" * 60


@dataclass
class _FakeClaudeFooter:
    """
    Claude Code 2.1.290's footer focus, as observed against the real TUI.

    Pressing Down in an empty input box moves focus to the background-shells
    item, then into the agent list. While the footer holds focus a paste is
    lost and Enter acts on the footer. Space hands focus back to the input
    box and, there or in the footer, types a space into it.

    Viewing a background agent (2.1.283) empties main's circle, titles the
    box's rule, shows ``Message @<agent>…`` in the empty box and sends Enter's
    draft to that agent. The view and main share one draft. *person_opens_agent_view_at*
    opens agent 1's view at the next ``"paste"``, swallowed ``"Enter"``, or right
    after a ``"capture"`` that shows a draft. The first *enters_lost* Enters do nothing.
    """

    focus: str = "input"
    selected: int = 0
    viewing: int = 0
    draft: str = ""
    submitted: list[str] = field(default_factory=list)
    sent_to_agent: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    person_opens_agent_view_at: str | None = None
    enters_lost: int = 0

    def pane(self) -> str:
        """
        Render the pane the way ``capture-pane -p`` returns it.

        :returns: Transcript, framed input box, status rows and agent list.
        """
        list_focused = self.focus == "list"
        rows = []
        for idx, name in enumerate(_AGENTS):
            glyph = "●" if idx == self.viewing else "◯"
            lead = "❯ " if list_focused and idx == self.selected else "  "
            task = "" if idx == 0 else f"  Sleep and monitor {idx}"
            rows.append(f"{lead}{glyph} {name}{task}")
        hint = "  ↑/↓ to select" if list_focused else "  ⏵⏵ auto mode on · 2 shells"
        opening_rule, composer = _RULE, f"❯ {self.draft}"
        if self.viewing:
            opening_rule = f"{_RULE} Sleep and monitor {self.viewing} ─"
            if not self.draft:
                composer = f"❯\xa0Message @{_AGENTS[self.viewing]}…"
        frame = "\n".join(
            [
                "● I started 2 general-purpose agents in the background.",
                opening_rule,
                composer,
                _RULE,
                "  Opus │ medium │ 39.1k/1M $0.32 │ git:master",
                hint,
                *rows,
            ]
        )
        if self.person_opens_agent_view_at == "capture" and self.draft.strip():
            self.person_opens_agent_view_at, self.viewing = None, 1
        return frame

    def press(self, key: str) -> None:
        """
        Apply one tmux key the way the TUI handles it.

        :param key: A tmux key name, a CSI-u sequence, or literal typed text.
        """
        self.keys.append(key)
        if self.focus != "input":
            if key == "Space":
                self.focus = "input"
                self.draft += " "
            return
        if key == "Space":
            self.draft += " "
        elif key == _CLEAR_ONE_ROW_COMPOSER:
            self.draft = ""
        elif key == "Enter":
            if self.enters_lost:
                self.enters_lost -= 1
                return
            if self.person_opens_agent_view_at == "Enter":
                self.person_opens_agent_view_at, self.viewing = None, 1
                return
            if self.draft.strip():
                (self.sent_to_agent if self.viewing else self.submitted).append(self.draft.strip())
            self.draft = ""
        elif key not in ("Escape", "Up", "Down"):
            self.draft += key

    def paste(self, text: str) -> None:
        """
        Deposit a bracketed paste into the input box, if it holds focus.

        :param text: The pasted text, e.g. ``"hello\\n"``.
        """
        if self.focus == "input":
            self.draft += text
        if self.person_opens_agent_view_at == "paste":
            self.person_opens_agent_view_at, self.viewing = None, 1


def _drive(monkeypatch: pytest.MonkeyPatch, tui: _FakeClaudeFooter) -> None:
    """
    Route the bridge's tmux calls to *tui*.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tui: The fake terminal to drive.
    """
    buffer = {"text": ""}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui.pane(), stderr="")
        if "load-buffer" in cmd:
            buffer["text"] = Path(cmd[-1]).read_bytes().decode().replace("\r", "\n")
        elif "paste-buffer" in cmd:
            tui.paste(buffer["text"])
        elif "send-keys" in cmd:
            tui.press(cmd[-1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)


@pytest.fixture
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Advertise a tmux target for a bridge rooted under *tmp_path*.

    :returns: The bridge directory.
    """
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.01)
    path = tmp_path / "bridge"
    write_tmux_target(path, socket_path=Path("/tmp/example/tmux.sock"), tmux_target="claude:0.0")
    return path


@pytest.mark.parametrize(
    ("focus", "selected"),
    [("shells", 0), ("list", 0), ("list", 1)],
    ids=["shells-item", "agent-list-on-main", "agent-list-on-sub-agent"],
)
def test_a_message_reaches_claude_while_the_footer_holds_focus(
    focus: str, selected: int, bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Focus left in the footer used to swallow the paste and the submit Enter.

    A person who arrowed down from the input box (to look at the shells or the
    agent list) and went back to the web UI saw the message never send. Space
    returns focus to the input box before the clear, without an Escape that
    would interrupt a running turn.
    """
    tui = _FakeClaudeFooter(focus=focus, selected=selected)
    _drive(monkeypatch, tui)

    inject_user_message(bridge_dir, content="yes 3am covers us-west-2")

    assert tui.submitted == ["yes 3am covers us-west-2"]
    assert tui.keys[0] == "Space"
    assert "Escape" not in tui.keys


def test_the_refocus_space_never_reaches_the_message(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the input box already focused, the typed space is cleared before the paste."""
    tui = _FakeClaudeFooter()
    _drive(monkeypatch, tui)

    inject_user_message(bridge_dir, content="hello")

    assert tui.submitted == ["hello"]
    assert tui.keys[:2] == ["Space", _CLEAR_ONE_ROW_COMPOSER]


def test_a_slash_command_reaches_claude_while_the_footer_holds_focus(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A settings change from the web UI is refocused the same way as a message."""
    tui = _FakeClaudeFooter(focus="list")
    _drive(monkeypatch, tui)

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert tui.submitted == ["/effort high"]
    assert tui.keys[:2] == ["Space", _CLEAR_ONE_ROW_COMPOSER]


@pytest.mark.parametrize(
    ("focus", "draft"),
    [("input", ""), ("list", ""), ("input", "ask it to stop")],
    ids=["input-box", "agent-list", "persons-draft-for-the-agent"],
)
def test_a_message_waits_while_the_terminal_shows_a_background_agent(
    focus: str, draft: str, bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A message sent while the terminal showed an agent's view used to reach that agent.

    The view keeps an ordinary input box, so nothing but the agent panel tells it
    apart. Nothing is typed there; the message waits until main is shown again.
    """
    tui = _FakeClaudeFooter(focus=focus, selected=1, viewing=1, draft=draft)
    _drive(monkeypatch, tui)

    with pytest.raises(ClaudeInputBoxOccupied, match="select main") as refused:
        inject_user_message(bridge_dir, content="yes 3am covers us-west-2")

    assert refused.value.surface == "a background agent's view"
    assert tui.keys == []
    assert tui.draft == draft
    assert not claude_pane_ready(bridge_dir)

    tui.viewing, tui.focus, tui.draft = 0, "input", ""
    assert claude_pane_ready(bridge_dir)
    inject_user_message(bridge_dir, content="yes 3am covers us-west-2")
    assert tui.submitted == ["yes 3am covers us-west-2"]
    assert tui.sent_to_agent == []


def test_a_slash_command_waits_while_the_terminal_shows_a_background_agent(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A settings change is refused rather than typed into the agent's input box."""
    tui = _FakeClaudeFooter(viewing=1)
    _drive(monkeypatch, tui)

    with pytest.raises(ClaudeInputBoxOccupied, match="select main"):
        claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert tui.keys == []
    assert tui.sent_to_agent == []


def test_an_agent_view_shown_after_a_torn_capture_gets_nothing(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The readiness gate refuses the view itself when the reclaim only saw an empty capture."""
    tui = _FakeClaudeFooter(viewing=1)
    _drive(monkeypatch, tui)
    render, torn = tui.pane, [""]
    monkeypatch.setattr(tui, "pane", lambda: torn.pop() if torn else render())

    with pytest.raises(ClaudeInputBoxOccupied):
        inject_user_message(bridge_dir, content="hello")

    assert tui.keys == []


def test_an_agent_view_cut_off_above_its_panel_gets_nothing(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the agent panel in the capture, the ``Message @<agent>…`` placeholder tells."""
    tui = _FakeClaudeFooter(viewing=1)
    _drive(monkeypatch, tui)
    render = tui.pane
    monkeypatch.setattr(tui, "pane", lambda: render().rsplit(_RULE, 1)[0] + _RULE)

    with pytest.raises(ClaudeInputBoxOccupied):
        inject_user_message(bridge_dir, content="hello")

    assert tui.keys == []


@pytest.mark.parametrize("enters_lost", [0, 1], ids=["first-enter", "retried-enter"])
def test_a_message_that_reads_like_the_agent_placeholder_reaches_main(
    enters_lost: int, bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no agent panel on screen, a pasted draft is not taken for the view's placeholder."""
    monkeypatch.setattr(claude_native_bridge, "_SUBMIT_RETRY_INTERVAL_S", 0.02)
    tui = _FakeClaudeFooter(enters_lost=enters_lost)
    _drive(monkeypatch, tui)
    render = tui.pane
    monkeypatch.setattr(tui, "pane", lambda: render().rsplit(_RULE, 1)[0] + _RULE)

    inject_user_message(bridge_dir, content="Message @team: deploying now…")

    assert tui.submitted == ["Message @team: deploying now…"]


@pytest.mark.parametrize(
    "opens_at", ["paste", "capture"], ids=["during-the-paste", "after-the-draft-shows"]
)
def test_an_agent_view_opened_before_enter_gets_nothing(
    opens_at: str, bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A view the person opens after the readiness gate has the pasted draft cleared, not sent."""
    tui = _FakeClaudeFooter(person_opens_agent_view_at=opens_at)
    _drive(monkeypatch, tui)

    with pytest.raises(ClaudeInputBoxOccupied):
        inject_user_message(bridge_dir, content="hello")

    assert "Enter" not in tui.keys
    assert tui.draft == ""
    assert tui.sent_to_agent == []


def test_an_agent_view_that_swallows_the_enter_gets_nothing(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The draft left in the view is cleared and refused at once, not retried or left behind."""
    monkeypatch.setattr(claude_native_bridge, "_SUBMIT_VERIFY_TIMEOUT_S", 0.3)
    monkeypatch.setattr(claude_native_bridge, "_SUBMIT_RETRY_INTERVAL_S", 0.02)
    tui = _FakeClaudeFooter(person_opens_agent_view_at="Enter")
    _drive(monkeypatch, tui)

    with pytest.raises(ClaudeInputBoxOccupied, match="select main"):
        inject_user_message(bridge_dir, content="hello")

    assert tui.keys.count("Enter") == 1
    assert tui.draft == ""
    assert tui.sent_to_agent == []


def test_a_slash_command_typed_as_an_agent_view_opens_gets_nothing(
    bridge_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A settings command is cleared from a view opened after it was typed, not submitted."""
    tui = _FakeClaudeFooter(person_opens_agent_view_at="capture")
    _drive(monkeypatch, tui)

    with pytest.raises(ClaudeInputBoxOccupied, match="select main"):
        claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert "Enter" not in tui.keys
    assert tui.draft == ""
    assert tui.sent_to_agent == []
