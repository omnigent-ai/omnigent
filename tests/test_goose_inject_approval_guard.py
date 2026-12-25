"""Goose message delivery and approval guard tests."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from omnigent.harnesses.goose_native import bridge, forwarder
from omnigent.inner import goose_native_executor
from omnigent.inner.executor import ExecutorError

_SELECTOR = (
    "  > echo example\n"
    "◆ Goose would like to call the above tool, do you allow?\n"
    "│ ● Allow\n"
    "│ ○ Always Allow\n"
    "│ ○ Deny\n"
    "│ ○ Cancel\n"
)
# A Goose 1.38 pane at startup, as tmux captures it: the banner draws ``( O)>`` inside
# the goose art, and the empty input prompt is ``> `` at column 0 followed by its hint.
_GOOSE_138_BANNER = (
    "\n"
    "   __( O)>  ● new session · example model\n"
    " \\____)     session_1 · /home/user/project\n"
    "   L L      goose is ready\n"
)
_INPUT = "> Enter to send · Ctrl+J newline\n"
_GOOSE_138_IDLE = _GOOSE_138_BANNER + _INPUT
# A tool's output left on screen after a Ctrl-C in the terminal, back at the empty prompt.
_CANCELLED_IN_TERMINAL = "─── shell | developer ───\ncommand: make build\n" + _INPUT

# Goose working: its output has scrolled the earlier prompt off the screen.
_BUSY = "─── shell | developer ───\ncommand: make build\n"
# Idle Goose after a denied and then an allowed approval, with tool output that says "Deny".
_ANSWERED = (
    "  > show status\n"
    "◇ Goose would like to call the above tool, do you allow?\n"
    "│ Deny\n"
    "  > update status\n"
    "◇ Goose would like to call the above tool, do you allow?\n"
    "│ Allow\n"
    '{"Effect": "Deny", "Action": "s3:*"}\n'
)
# A draft in the input box that reads like a selector but has no live glyphs.
_DRAFT = "> please check, do you allow these?\n- Allow: reads\n- Deny: writes\n"
# A long shell command with no spinner, under the prompt line of the message that started it.
_STATIC_UNDER_EARLIER_PROMPT = (
    "> earlier message\n─── shell | developer ───\ncommand: make build\n"
)
_USER_ROW = ("user", '[{"type": "text", "text": "earlier message"}]')
_TOOL_CALL_ROW = (
    "assistant",
    '[{"type": "toolreq", "id": "call-1", "name": "shell", "parameters": {}}]',
)
_TOOL_RESULT_ROW = ("tool", '[{"type": "toolresp", "id": "call-1", "output": "ok"}]')
_FINAL_REPLY_ROW = ("assistant", '[{"type": "text", "text": "Build finished."}]')


def _typed(text: str) -> str:
    """Goose's input prompt holding *text*; the hint is gone once anything is typed."""
    return f"> {text}\n"


def _report_status(bridge_dir: Path, status: str) -> None:
    """Record *status* as Goose's status hook would."""
    (bridge_dir / bridge._STATUS_FILE).write_text(status + "\n", encoding="utf-8")


def _goose_store(
    bridge_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[tuple[str, str]],
    stamps: list[int] | None = None,
) -> Path:
    """Write a Goose session store holding *rows*, tailed by the forwarder's persisted cursor.

    With *stamps*, the rows carry Goose's ``created_timestamp`` column.
    """
    db = bridge_dir / "sessions.db"
    with contextlib.closing(sqlite3.connect(db)) as con, con:
        if stamps is None:
            con.execute(
                "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "session_id TEXT, role TEXT, content_json TEXT)"
            )
            con.executemany(
                "INSERT INTO messages (session_id, role, content_json) VALUES ('g1', ?, ?)", rows
            )
        else:
            con.execute(
                "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "session_id TEXT, role TEXT, "
                "content_json TEXT, created_timestamp INTEGER)"
            )
            con.executemany(
                "INSERT INTO messages (session_id, role, content_json, created_timestamp) "
                "VALUES ('g1', ?, ?, ?)",
                [
                    (role, content, stamp)
                    for (role, content), stamp in zip(rows, stamps, strict=True)
                ],
            )
    (bridge_dir / "goose_forwarder.json").write_text(
        json.dumps({"goose_session_id": "g1", "last_id": 0})
    )
    monkeypatch.setenv("GOOSE_SESSIONS_DB", str(db))
    return db


class _FakeTmux:
    """Records tmux commands and serves scripted captures, before and after the paste.

    Each list is consumed one capture at a time and its last entry repeats; a
    callable is called for every capture. A capture with scrollback returns
    *history* if given, else the last screen captured.
    """

    def __init__(
        self,
        before: list[str | None] | Callable[[], str | None],
        after: list[str | None] | Callable[[], str | None],
        history: str | None = None,
    ) -> None:
        self._before = before
        self._after = after
        self._history = history
        self._last: str | None = None
        self.commands: list[tuple[str, ...]] = []
        self.payloads: list[bytes] = []
        self.captures = 0
        #: The last screen captured when Enter was sent.
        self.screen_at_enter: str | None = None

    def capture(self, _socket: str, _target: str, history_lines: int = 0) -> str | None:
        if history_lines:
            return self._history if self._history is not None else self._last
        self.captures += 1
        panes = self._after if self.pasted else self._before
        if callable(panes):
            pane = panes()
        else:
            pane = panes[0]
            if len(panes) > 1:
                panes.pop(0)
        self._last = pane
        return pane

    def run(self, _socket: str, *args: str) -> None:
        if args[0] == "load-buffer":
            self.payloads.append(Path(args[-1]).read_bytes())
        if args[0] == "send-keys" and args[-1] == "Enter":
            self.screen_at_enter = self._last
        self.commands.append(args)

    def buffers(self, command: str) -> list[str]:
        return [c[c.index("-b") + 1] for c in self.commands if c[0] == command]

    @property
    def pasted(self) -> bool:
        return any(c[0] == "paste-buffer" for c in self.commands)

    @property
    def submitted(self) -> bool:
        return any(c[0] == "send-keys" and c[-1] == "Enter" for c in self.commands)

    @property
    def backspaces(self) -> int:
        return sum(c.count("BSpace") for c in self.commands if c[0] == "send-keys")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(bridge.APPROVAL_GUARD_ENV_VAR, raising=False)
    monkeypatch.setattr(bridge, "_POLL_INTERVAL_S", 0.0)
    # Load the selector parser's lazy import up front so it doesn't use up the short bounds below.
    bridge._selector_live("")
    with contextlib.ExitStack() as stack:

        def install(
            before: list[str | None] | Callable[[], str | None],
            after: list[str | None] | None = None,
            alive: list[bool] | None = None,
            history: str | None = None,
        ) -> _FakeTmux:
            tmux = _FakeTmux(before, after if after is not None else before, history)
            info = {"socket_path": "s", "tmux_target": "t"}
            stack.enter_context(
                mock.patch.object(bridge, "_wait_for_tmux_info", return_value=info)
            )
            liveness = mock.Mock(side_effect=alive) if alive else mock.Mock(return_value=True)
            stack.enter_context(mock.patch.object(bridge, "_session_alive", liveness))
            stack.enter_context(mock.patch.object(bridge, "_settle_pane"))
            # None scripts a failed capture (tmux timeout, error or non-zero exit).
            stack.enter_context(
                mock.patch.object(bridge, "_capture_pane_or_none", side_effect=tmux.capture)
            )
            stack.enter_context(mock.patch.object(bridge, "_run_tmux", side_effect=tmux.run))
            # The paste-commit wait sleeps in a worker thread; skip those pauses.
            stack.enter_context(mock.patch.object(bridge.time, "sleep"))
            return tmux

        yield install


def _inject(bridge_dir: Path, content: str = "please continue", **kwargs: float) -> None:
    asyncio.run(bridge.inject_user_message(bridge_dir, content=content, **kwargs))


def test_busy_pane_waits_then_refuses_at_the_bound_without_pasting(fake, tmp_path: Path) -> None:
    tmux = fake([_BUSY])
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path, prompt_timeout_s=0.3)
    assert "still working" in str(excinfo.value)
    assert tmux.captures > 1
    # Nothing was typed: no draft clear, no paste, no Enter.
    assert tmux.commands == []


def test_pane_still_changing_under_an_earlier_prompt_is_not_idle(fake, tmp_path: Path) -> None:
    # The previous message's prompt line stays on screen while a spinner animates below it.
    frames = itertools.cycle(
        ["> earlier message\n◐ Thinking...\n", "> earlier message\n◓ Thinking...\n"]
    )
    tmux = fake(lambda: next(frames))
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path, prompt_timeout_s=0.05)
    assert "still working" in str(excinfo.value)
    assert tmux.commands == []


def test_prompt_appearing_during_the_wait_delivers(fake, tmp_path: Path) -> None:
    tmux = fake([_BUSY, _BUSY, _BUSY, _INPUT], after=[_typed("please continue")])
    _inject(tmp_path)
    assert tmux.pasted
    assert tmux.commands[-1] == ("send-keys", "-t", "t", "Enter")


def test_unknown_settled_screen_is_logged_and_never_pasted(fake, tmp_path: Path, caplog) -> None:
    tmux = fake(["some screen without a prompt\n"])
    with (
        caplog.at_level("WARNING", logger=bridge.__name__),
        pytest.raises(bridge.GooseApprovalPendingError),
    ):
        _inject(tmp_path, prompt_timeout_s=0.3)
    assert "without a recognised input prompt" in caplog.text
    # Pane contents are never logged.
    assert "some screen" not in caplog.text
    assert not tmux.pasted


def test_message_is_held_while_the_selector_stays_and_refused_if_goose_exits(
    fake, tmp_path: Path, caplog
) -> None:
    tmux = fake([_SELECTOR], alive=[True, False])
    with (
        caplog.at_level("WARNING", logger=bridge.__name__),
        pytest.raises(bridge.GooseApprovalPendingError) as excinfo,
    ):
        _inject(tmp_path, prompt_timeout_s=0.05)
    assert "exited" in str(excinfo.value)
    assert not tmux.pasted
    assert "did not deliver" in caplog.text
    assert "echo example" not in caplog.text


def test_goose_exit_is_reported_as_an_exit(fake, tmp_path: Path) -> None:
    tmux = fake([None], alive=[True, False])
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path)
    assert "goose exited" in str(excinfo.value)
    assert "could not read" not in str(excinfo.value)
    assert not tmux.pasted


def test_message_is_delivered_once_the_selector_is_answered(fake, tmp_path: Path) -> None:
    tmux = fake(
        [_SELECTOR, _SELECTOR, _ANSWERED + _INPUT], after=[_ANSWERED + _typed("please continue")]
    )
    _inject(tmp_path)
    assert tmux.submitted


@pytest.mark.parametrize(
    ("pane", "live"),
    [
        (_SELECTOR, True),
        (_SELECTOR + "└\n\n", True),
        (_ANSWERED + _SELECTOR, True),
        (_ANSWERED + _INPUT, False),
        (_ANSWERED, False),
        (_SELECTOR + _INPUT, False),
        (_INPUT + "Deny\n", False),
        (_DRAFT, False),
        ("> Goose would like to call the above tool, do you allow?\n│ ● Allow\n│ ○ Deny\n", False),
    ],
)
def test_only_a_live_selector_at_the_end_of_the_pane_counts(pane: str, live: bool) -> None:
    assert bridge._selector_live(pane) is live


def test_draft_mentioning_allow_and_deny_is_not_live(fake, tmp_path: Path) -> None:
    assert bridge._pane_state(_DRAFT) == "prompt"
    # A draft taller than its prompt line isn't the bottom of the screen, so Goose's
    # waiting report decides.
    _report_status(tmp_path, "waiting")
    tmux = fake([_DRAFT], after=[_typed("please continue")])
    _inject(tmp_path)
    assert tmux.submitted


@pytest.mark.parametrize(
    ("screen", "delivered"),
    [
        (_STATIC_UNDER_EARLIER_PROMPT, False),
        (_DRAFT, False),
        (_BUSY + _INPUT, True),
        (_INPUT, True),
    ],
)
def test_screen_alone_counts_only_a_prompt_at_the_bottom(
    fake, tmp_path: Path, screen: str, delivered: bool
) -> None:
    # With no session store and no status report, output under an earlier prompt line
    # means a tool is still running, so the message is held.
    tmux = fake([screen], after=[_typed("please continue")])
    if delivered:
        _inject(tmp_path)
    else:
        with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
            _inject(tmp_path, prompt_timeout_s=0.2)
        assert tmux.commands == []
    assert tmux.submitted is delivered


def test_thinking_report_holds_a_turn_the_store_shows_ended(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _goose_store(
        tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW, _TOOL_RESULT_ROW, _FINAL_REPLY_ROW]
    )
    _report_status(tmp_path, "thinking")
    tmux = fake([_GOOSE_138_IDLE], after=[_GOOSE_138_BANNER + _typed("please continue")])
    with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert tmux.commands == []


def test_output_appearing_after_the_paste_holds_the_enter_until_the_prompt_is_back(
    fake, tmp_path: Path
) -> None:
    typed = _typed("please continue")
    busy = typed + _BUSY
    tmux = fake([_INPUT], after=[busy, busy, busy, typed])
    _inject(tmp_path)
    assert tmux.submitted
    # Enter went out only once the output was gone and the typed prompt was the bottom again.
    assert tmux.screen_at_enter == typed


def test_output_that_stays_after_the_paste_withholds_the_enter(fake, tmp_path: Path) -> None:
    tmux = fake([_INPUT], after=[_typed("please continue") + _BUSY])
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path, prompt_timeout_s=0.3)
    assert excinfo.value.pasted
    assert not tmux.submitted


def test_idle_screen_with_answered_prompts_delivers(fake, tmp_path: Path) -> None:
    tmux = fake([_ANSWERED + _INPUT], after=[_ANSWERED + _typed("please continue")])
    _inject(tmp_path)
    assert tmux.submitted


def test_selector_appearing_before_the_enter_holds_it(fake, tmp_path: Path) -> None:
    typed = _typed("please continue")
    tmux = fake([_INPUT], after=[typed, _SELECTOR, _SELECTOR, _SELECTOR, typed])
    _inject(tmp_path)
    # Enter went out only after the selector was gone and the prompt was back.
    assert tmux.submitted
    assert tmux.screen_at_enter == typed


def test_selector_that_stays_before_the_enter_withholds_it(fake, tmp_path: Path) -> None:
    tmux = fake([_INPUT], after=[_typed("please continue"), _SELECTOR])
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert "tool approval" in str(excinfo.value)
    assert tmux.pasted
    assert not tmux.submitted
    # No keys go to a selector that may still be live.
    assert tmux.backspaces == 0


def test_overlapping_deliveries_use_separate_buffers(fake, tmp_path: Path) -> None:
    tmux = fake([_INPUT], after=[_typed("first message\nsecond message")])

    async def both() -> tuple[BaseException | None, BaseException | None]:
        return await asyncio.gather(
            bridge.inject_user_message(tmp_path, content="first message", prompt_timeout_s=0.3),
            bridge.inject_user_message(tmp_path, content="second message", prompt_timeout_s=0.3),
            return_exceptions=True,
        )

    results = asyncio.run(both())
    loaded = tmux.buffers("load-buffer")
    assert len(set(loaded)) == 2
    assert sorted(tmux.buffers("paste-buffer")) == sorted(loaded)
    assert sorted(tmux.payloads) == [b"first message", b"second message"]
    # Each sees the other's text in the input box, so neither sends an Enter that would
    # submit both. The executor's inject lock keeps real deliveries from overlapping.
    assert all(
        isinstance(result, bridge.GooseApprovalPendingError) and result.pasted
        for result in results
    )
    assert not tmux.submitted


def test_unreadable_pane_after_the_paste_deletes_every_typed_character(
    fake, tmp_path: Path
) -> None:
    content = "first line\nsecond line"
    tmux = fake([_INPUT], after=[_typed(content), None])
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path, content=content, timeout_s=0.0)
    assert "cleared and not sent" in str(excinfo.value)
    assert not tmux.submitted
    # One BSpace per typed character, the line break included, so no line is left.
    assert tmux.backspaces == len(content)


def test_a_failed_capture_after_the_paste_is_retried(fake, tmp_path: Path) -> None:
    typed = _typed("please continue")
    tmux = fake([_INPUT], after=[typed, None, typed])
    _inject(tmp_path)
    assert tmux.submitted
    assert tmux.backspaces == 0


def test_a_failed_capture_after_a_long_hold_is_retried(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "_POLL_INTERVAL_S", 0.01)
    # The selector holds longer than the unreadable limit, then one capture fails.
    tmux = fake([_SELECTOR] * 10 + [None, _INPUT], after=[_typed("please continue")])
    _inject(tmp_path, timeout_s=0.05)
    assert tmux.submitted


@pytest.mark.parametrize(
    ("content", "payload"),
    [
        ("line one\nline two\n", b"line one\rline two"),
        ("ends in a backslash \\", b"ends in a backslash \\ "),
        ("plain", b"plain"),
    ],
)
def test_guarded_paste_keeps_interior_breaks_and_drops_the_trailing_one(
    fake, tmp_path: Path, content: str, payload: bytes
) -> None:
    tmux = fake([_INPUT], after=[_typed(content)])
    _inject(tmp_path, content=content)
    assert tmux.payloads == [payload]


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "OFF", " False "])
def test_off_switch_restores_base_delivery(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    tmux = fake([_SELECTOR], after=[_SELECTOR + "please continue"])
    monkeypatch.setenv(bridge.APPROVAL_GUARD_ENV_VAR, value)
    assert not bridge.approval_guard_enabled()
    _inject(tmp_path, content="please continue")
    assert tmux.payloads == [b"please continue\r"]
    assert tmux.submitted


@pytest.mark.parametrize("value", ["1", "true", "on", ""])
def test_guard_stays_on_for_other_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(bridge.APPROVAL_GUARD_ENV_VAR, value)
    assert bridge.approval_guard_enabled()


def test_static_screen_under_an_earlier_prompt_waits_while_the_turn_is_open(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW])
    assert bridge._pane_state(_STATIC_UNDER_EARLIER_PROMPT) == "prompt"
    tmux = fake([_STATIC_UNDER_EARLIER_PROMPT])
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert "still working" in str(excinfo.value)
    assert not excinfo.value.pasted
    assert tmux.commands == []


def test_turn_ended_in_the_session_store_delivers(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _goose_store(
        tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW, _TOOL_RESULT_ROW, _FINAL_REPLY_ROW]
    )
    tmux = fake(
        [_STATIC_UNDER_EARLIER_PROMPT + _INPUT],
        after=[_STATIC_UNDER_EARLIER_PROMPT + _typed("please continue")],
    )
    _inject(tmp_path)
    assert tmux.submitted


def test_turn_end_is_read_past_the_forwarder_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW])
    turn = bridge._goose_turn_open(tmp_path)
    assert turn is not None
    assert (turn.open, turn.row) == (True, 2)
    with contextlib.closing(sqlite3.connect(db)) as con, con:
        con.executemany(
            "INSERT INTO messages (session_id, role, content_json) VALUES ('g1', ?, ?)",
            [_TOOL_RESULT_ROW, _FINAL_REPLY_ROW],
        )
    turn = bridge._goose_turn_open(tmp_path)
    assert turn is not None
    assert (turn.open, turn.row) == (False, 4)

    # A turn longer than the bounded read counts as running, even once it has ended, and
    # still reports its true latest row for the stall backstop.
    monkeypatch.setattr(bridge, "_MAX_CURRENT_TURN_ROWS", 3)
    turn = bridge._goose_turn_open(tmp_path)
    assert turn is not None
    assert (turn.open, turn.row, turn.awaiting_reply) == (True, 4, False)


def test_turn_stopped_from_the_web_ui_counts_as_ended(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW])
    tmux = fake(
        [_STATIC_UNDER_EARLIER_PROMPT + _INPUT],
        after=[_STATIC_UNDER_EARLIER_PROMPT + _typed("please continue")],
    )
    bridge.inject_interrupt(tmp_path)
    assert ("send-keys", "-t", "t", "Escape") in tmux.commands
    _inject(tmp_path)
    assert tmux.submitted


def test_stalled_open_turn_stays_held_past_the_forwarder_backstop(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A tool can run for minutes without writing a row, so a quiet open turn is not ended.
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW])
    monkeypatch.setattr(forwarder, "_STALLED_TURN_IDLE_S", 0.0)
    tmux = fake([_INPUT], after=[_typed("please continue")])
    with caplog.at_level("WARNING", logger=bridge.__name__):
        with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
            _inject(tmp_path, prompt_timeout_s=0.2)
    assert tmux.commands == []
    assert caplog.text.count("no new row for") == 1


def test_open_turn_ends_once_goose_reports_waiting_after_its_latest_row(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A turn that died part-way keeps its tool rows open while Goose idles at its prompt.
    now = int(time.time())
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW], stamps=[now - 120, now - 60])
    _report_status(tmp_path, "waiting")
    tmux = fake([_INPUT], after=[_typed("please continue")])
    with caplog.at_level("INFO", logger=bridge.__name__):
        _inject(tmp_path)
    assert tmux.submitted
    assert "after its latest stored row" in caplog.text


def test_waiting_report_older_than_the_latest_row_still_holds(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A row written after Goose's last report means Goose went on working.
    now = int(time.time())
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW], stamps=[now - 120, now - 10])
    _report_status(tmp_path, "waiting")
    os.utime(tmp_path / bridge._STATUS_FILE, (now - 60, now - 60))
    tmux = fake([_INPUT], after=[_typed("please continue")])
    with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert tmux.commands == []


def test_waiting_report_in_the_latest_rows_second_is_decided_by_a_settled_prompt(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # Within one second of its last row, the report can't be ordered against the row, so a
    # prompt settled at the bottom of the screen decides.
    stamp = int(time.time()) - 30
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW], stamps=[stamp - 60, stamp])
    _report_status(tmp_path, "waiting")
    os.utime(tmp_path / bridge._STATUS_FILE, (stamp + 0.5, stamp + 0.5))
    tmux = fake([_INPUT], after=[_typed("please continue")])
    with caplog.at_level("INFO", logger=bridge.__name__):
        _inject(tmp_path)
    assert tmux.submitted
    assert "in the second of its latest stored row" in caplog.text


def test_waiting_report_in_the_latest_rows_second_with_output_under_the_prompt_still_holds(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A prompt with output under it belongs to an earlier message, so the report decides nothing.
    stamp = int(time.time()) - 30
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW], stamps=[stamp - 60, stamp])
    _report_status(tmp_path, "waiting")
    os.utime(tmp_path / bridge._STATUS_FILE, (stamp + 0.5, stamp + 0.5))
    tmux = fake([_STATIC_UNDER_EARLIER_PROMPT], after=[_typed("please continue")])
    with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert tmux.commands == []


def test_a_notice_above_the_typed_prompt_still_delivers(fake, tmp_path: Path) -> None:
    # The screen changed after the paste, but only above the prompt holding the message.
    tmux = fake(
        [_INPUT], after=["notice: a new version is available\n" + _typed("please continue")]
    )
    _inject(tmp_path, prompt_timeout_s=0.5)
    assert tmux.submitted


def test_stale_waiting_report_does_not_release_enter_over_output_under_the_draft(
    fake, tmp_path: Path
) -> None:
    # A report from before the paste says waiting, but output is drawn under the draft.
    _report_status(tmp_path, "waiting")
    busy = _typed("please continue") + "─── shell | developer ───\ncommand: make build\n"
    tmux = fake([_INPUT], after=[busy])
    with pytest.raises(bridge.GooseApprovalPendingError, match="still typed") as excinfo:
        _inject(tmp_path, prompt_timeout_s=0.3)
    assert excinfo.value.pasted
    assert not tmux.submitted


def test_message_whose_own_text_looks_like_a_selector_delivers(fake, tmp_path: Path) -> None:
    content = (
        "please check\n◆ Goose would like to call the above tool, do you allow?\n"
        "│ ● Allow\n│ ○ Deny"
    )
    idle = _ANSWERED + _INPUT
    typed = _ANSWERED + _typed(content)
    assert bridge._pane_state(typed) == "selector"
    tmux = fake([idle], after=[typed])
    _inject(tmp_path, content=content, prompt_timeout_s=0.2)
    assert tmux.submitted


def test_message_that_scrolls_the_screen_still_counts_as_only_its_own_text() -> None:
    idle = "line one\nline two\n" + _INPUT
    typed = "line two\n> do you allow?\n│ ● Allow\n│ ○ Deny\n"
    assert bridge._only_typed_text_changed(idle, typed, "do you allow?\n│ ● Allow\n│ ○ Deny")
    # A selector drawn under the typed text is not the typed text.
    assert not bridge._only_typed_text_changed(
        idle, "line one\nline two\n" + _typed("hi") + _SELECTOR, "hi"
    )
    # Changed output above the prompt is not the typed text either.
    assert not bridge._only_typed_text_changed(idle, "other\n> hi\n", "hi")


def test_goose_138_screen_with_its_banner_delivers(fake, tmp_path: Path) -> None:
    # The banner's ``( O)>`` is not an input prompt.
    assert bridge._pane_state(_GOOSE_138_BANNER) == "busy"
    assert bridge._pane_state(_GOOSE_138_IDLE) == "prompt"
    tmux = fake([_GOOSE_138_IDLE], after=[_GOOSE_138_BANNER + _typed("please continue")])
    _inject(tmp_path)
    assert tmux.payloads == [b"please continue"]
    assert tmux.submitted


@pytest.mark.parametrize("vte_version", [None, "7600"])
def test_vte_version_does_not_change_the_prompt_match(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vte_version: str | None
) -> None:
    # Goose 1.38 and later draw ``> `` whatever the terminal, and the runner's panes
    # inherit a VTE terminal's env.
    if vte_version is None:
        monkeypatch.delenv("VTE_VERSION", raising=False)
    else:
        monkeypatch.setenv("VTE_VERSION", vte_version)
    assert bridge._pane_state(_GOOSE_138_BANNER + ">\n") == "prompt"
    assert bridge._pane_state(_GOOSE_138_BANNER + "🪿 \n") == "busy"
    tmux = fake([_GOOSE_138_IDLE], after=[_GOOSE_138_BANNER + _typed("please continue")])
    _inject(tmp_path)
    assert tmux.submitted


def test_idle_goose_with_the_users_row_last_delivers_promptly(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A turn that hit a provider error ends without a reply row.
    _goose_store(tmp_path, monkeypatch, [_USER_ROW])
    _report_status(tmp_path, "waiting")
    tmux = fake([_GOOSE_138_IDLE], after=[_GOOSE_138_BANNER + _typed("please continue")])
    started = time.monotonic()
    with caplog.at_level("INFO", logger=bridge.__name__):
        _inject(tmp_path, prompt_timeout_s=60.0)
    assert tmux.submitted
    assert time.monotonic() - started < 5.0
    assert "treating it as ended" in caplog.text
    # The report is dropped before the Enter, so the next delivery needs a fresh one.
    assert bridge._reported_status(tmp_path) is None


@pytest.mark.parametrize(
    "screen", [_GOOSE_138_IDLE, _GOOSE_138_BANNER + _typed("half-typed in the terminal")]
)
def test_waiting_report_delivers_with_the_hint_or_a_draft_showing(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, screen: str
) -> None:
    _goose_store(tmp_path, monkeypatch, [_USER_ROW])
    _report_status(tmp_path, "waiting")
    tmux = fake([screen], after=[_GOOSE_138_BANNER + _typed("please continue")])
    started = time.monotonic()
    _inject(tmp_path, prompt_timeout_s=60.0)
    assert tmux.submitted
    assert time.monotonic() - started < 5.0


def test_message_sent_during_a_running_tool_waits_for_the_waiting_report(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Goose 1.38 stores a tool's request only with its result, so a running tool
    # leaves the user's row alone in the store under a static screen.
    _goose_store(tmp_path, monkeypatch, [_USER_ROW])
    _report_status(tmp_path, "thinking")
    flip_after = 20
    reported_at: list[int] = []

    def screen() -> str:
        if tmux.captures == flip_after:
            _report_status(tmp_path, "waiting")
            reported_at.append(tmux.captures)
        return _STATIC_UNDER_EARLIER_PROMPT if not tmux.pasted else _typed("please continue")

    tmux = fake(screen)
    _inject(tmp_path, prompt_timeout_s=60.0)
    assert reported_at == [flip_after]
    assert tmux.submitted


def test_running_tool_without_a_waiting_report_is_refused_at_the_bound(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _goose_store(tmp_path, monkeypatch, [_USER_ROW])
    _report_status(tmp_path, "thinking")
    tmux = fake([_STATIC_UNDER_EARLIER_PROMPT])
    with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert tmux.commands == []


def test_terminal_ctrl_c_then_waiting_delivers_promptly(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Goose 1.38 keeps a terminal cancel in memory only, leaving the user's row alone in the store.
    _goose_store(tmp_path, monkeypatch, [_USER_ROW])
    _report_status(tmp_path, "waiting")
    tmux = fake([_CANCELLED_IN_TERMINAL], after=[_typed("please continue")])
    started = time.monotonic()
    _inject(tmp_path, prompt_timeout_s=60.0)
    assert tmux.submitted
    assert time.monotonic() - started < 5.0


@pytest.mark.parametrize(("status", "delivered"), [("waiting", True), ("thinking", False)])
def test_waiting_report_decides_when_the_store_cannot_say(
    fake, tmp_path: Path, status: str, delivered: bool
) -> None:
    # No forwarder state: the store can't say which turn is Goose's.
    _report_status(tmp_path, status)
    tmux = fake([_STATIC_UNDER_EARLIER_PROMPT], after=[_typed("please continue")])
    if delivered:
        _inject(tmp_path)
    else:
        with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
            _inject(tmp_path, prompt_timeout_s=0.2)
    assert tmux.submitted is delivered


@pytest.mark.parametrize("user_hook", [None, "user"])
def test_status_hook_records_goose_status_and_chains_the_users_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_hook: str | None
) -> None:
    monkeypatch.delenv(bridge.APPROVAL_GUARD_ENV_VAR, raising=False)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridge root")
    seen = tmp_path / "user hook saw"
    if user_hook is None:
        monkeypatch.delenv(bridge.STATUS_HOOK_ENV_VAR, raising=False)
    else:
        script = tmp_path / "user hook.sh"
        script.write_text(f'printf "%s" "$1" > {shlex.quote(str(seen))}\n', encoding="utf-8")
        monkeypatch.setenv(bridge.STATUS_HOOK_ENV_VAR, f"/bin/sh {shlex.quote(str(script))}")
    env = bridge.build_goose_native_spawn_env("session-1")
    bridge_dir = Path(env[bridge.BRIDGE_DIR_ENV_VAR])
    # The hook runs the harness's own script from the bridge dir, never a workspace path.
    assert (
        env[bridge.STATUS_HOOK_ENV_VAR]
        == f"/bin/sh {shlex.quote(str(bridge_dir / bridge._STATUS_HOOK_SCRIPT))}"
    )
    for status in ("thinking", "waiting"):
        # How Goose runs the hook.
        subprocess.run(
            ["sh", "-c", f"{env[bridge.STATUS_HOOK_ENV_VAR]} {status}"], check=True, timeout=10
        )
        assert bridge._reported_status(bridge_dir) == status
        if user_hook is not None:
            assert seen.read_text(encoding="utf-8") == status
    # A respawn whose env already carries our hook doesn't chain to itself.
    monkeypatch.setenv(bridge.STATUS_HOOK_ENV_VAR, env[bridge.STATUS_HOOK_ENV_VAR])
    bridge.build_goose_native_spawn_env("session-1")
    assert "hook=" not in (bridge_dir / bridge._STATUS_HOOK_SCRIPT).read_text(encoding="utf-8")


def test_status_hook_is_not_set_with_the_guard_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(bridge.APPROVAL_GUARD_ENV_VAR, "0")
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path)
    assert bridge.STATUS_HOOK_ENV_VAR not in bridge.build_goose_native_spawn_env("session-1")


@pytest.mark.parametrize(("row_age_s", "logged"), [(400.0, True), (0.0, False)])
def test_stall_backstop_counts_from_the_latest_rows_write_time(
    fake,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    row_age_s: float,
    logged: bool,
) -> None:
    stamp = int(time.time() - row_age_s)
    _goose_store(tmp_path, monkeypatch, [_USER_ROW, _TOOL_CALL_ROW], stamps=[stamp, stamp])
    tmux = fake([_GOOSE_138_IDLE], after=[_GOOSE_138_BANNER + _typed("please continue")])
    with caplog.at_level("WARNING", logger=bridge.__name__):
        with pytest.raises(bridge.GooseApprovalPendingError, match="still working"):
            _inject(tmp_path, prompt_timeout_s=0.2)
    # The stall is logged, but the open turn is still held.
    assert not tmux.submitted
    assert ("no new row for" in caplog.text) is logged


def test_draft_taller_than_the_pane_ending_like_a_selector_delivers(fake, tmp_path: Path) -> None:
    log = [f"2026-12-05T01:{minute:02d}:00Z INFO step {minute} ok" for minute in range(57)]
    bullets = ["* please check, do you allow these?", "- Allow: reads", "- Deny: writes"]
    content = "\n".join(log + bullets)
    history = _GOOSE_138_BANNER + _typed(content)
    # A 24-row pane shows only the draft's tail, which reads like a live selector.
    screen = "\n".join(history.splitlines()[-24:]) + "\n"
    assert bridge._pane_state(screen) == "selector"
    assert not bridge._only_typed_text_changed(_GOOSE_138_IDLE, screen, content)
    tmux = fake([_GOOSE_138_IDLE], after=[screen], history=history)
    _inject(tmp_path, content=content, prompt_timeout_s=0.2)
    assert tmux.submitted
    # The next message is not held by the first one.
    tmux = fake([_GOOSE_138_IDLE], after=[_GOOSE_138_BANNER + _typed("next message")])
    _inject(tmp_path, content="next message", prompt_timeout_s=0.2)
    assert tmux.submitted


def test_held_enter_finds_the_prompt_of_a_draft_taller_than_the_pane_in_scrollback(
    fake, tmp_path: Path
) -> None:
    content = "\n".join(f"step {i} ok" for i in range(60))
    _report_status(tmp_path, "waiting")
    # A notice drawn above the prompt after the paste holds the Enter.
    history = _GOOSE_138_BANNER + "notice: a new version is available\n" + _typed(content)
    screen = "\n".join(history.splitlines()[-24:]) + "\n"
    assert bridge._pane_state(screen) == "busy"
    assert not bridge._only_typed_text_changed(_GOOSE_138_IDLE, history, content)
    tmux = fake([_GOOSE_138_IDLE], after=[screen], history=history)
    _inject(tmp_path, content=content, prompt_timeout_s=0.5)
    assert tmux.submitted


@pytest.mark.parametrize(
    ("control", "shown"),
    [
        ("\x1b[31m", "build log: [31mfailed[31m at step 3"),
        ("\x07", "build log: failed at step 3"),
        ("\x00", "build log: failed at step 3"),
        ("\x7f", "build log: failed at step 3"),
        ("\x9b", "build log: failed at step 3"),
    ],
)
def test_message_with_control_characters_gets_its_enter(
    fake, tmp_path: Path, control: str, shown: str
) -> None:
    # tmux renders no control characters, so the paste drops them and the screen shows the rest.
    content = f"build log: {control}failed{control} at step 3"
    tmux = fake([_INPUT], after=[_typed(shown)])
    _inject(tmp_path, content=content, prompt_timeout_s=0.5)
    assert tmux.submitted
    assert tmux.payloads[0].decode("utf-8") == shown


def test_typed_text_is_the_pasted_text() -> None:
    content = "a\r\nb\x1b[0m\tc\x07\x7fd\x85"
    assert bridge._typed_text(content) == "a\nb[0m\tcd"
    assert bridge._paste_payload_bytes(content) == b"a\rb[0m\tcd"


def test_message_of_only_control_characters_is_not_typed(fake, tmp_path: Path) -> None:
    tmux = fake([_INPUT])
    with pytest.raises(RuntimeError, match="non-empty"):
        _inject(tmp_path, content="\x1b\x07\r\n")
    assert tmux.commands == []


def test_prompt_holds_only_typed_text_finds_the_draft_row_past_quoted_lines() -> None:
    typed = "see this:\n> quoted line\nthanks"
    assert bridge._prompt_holds_only_typed_text(
        "older\n> see this:\n> quoted line\nthanks\n", typed
    )
    assert not bridge._prompt_holds_only_typed_text(
        "> see this:\n> quoted line\nthanks\nmore output\n", typed
    )


def test_draft_scrollback_read_grows_with_the_typed_text() -> None:
    long_message = "\n".join(f"line {i}" for i in range(2600))
    assert bridge._draft_history_lines(long_message) > 2600 + bridge._DRAFT_HISTORY_LINES
    assert bridge._draft_history_lines("hi") == bridge._DRAFT_HISTORY_LINES


def test_prompt_like_line_inside_the_draft_does_not_split_it(fake, tmp_path: Path) -> None:
    content = (
        "from the docs:\n> quoted line\n"
        "◆ Goose would like to call the above tool, do you allow?\n│ ● Allow\n│ ○ Deny"
    )
    idle = _ANSWERED + _INPUT
    typed = _ANSWERED + _typed(content)
    assert bridge._pane_state(typed) == "selector"
    assert bridge._only_typed_text_changed(idle, typed, content)
    tmux = fake([idle], after=[typed])
    _inject(tmp_path, content=content, prompt_timeout_s=0.2)
    assert tmux.submitted


def test_the_enter_hold_shares_the_delivery_deadline(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deadlines: list[float] = []
    real_wait = bridge._wait_for_input_prompt

    async def spy(*args, deadline: float, **kwargs):
        deadlines.append(deadline)
        return await real_wait(*args, deadline=deadline, **kwargs)

    monkeypatch.setattr(bridge, "_wait_for_input_prompt", spy)
    tmux = fake([_INPUT], after=[_typed("please continue"), _SELECTOR])
    with pytest.raises(bridge.GooseApprovalPendingError) as excinfo:
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert excinfo.value.pasted
    assert not tmux.submitted
    assert len(deadlines) == 2
    assert deadlines[0] == deadlines[1]


@pytest.mark.parametrize(("pasted", "undelivered"), [(False, True), (True, False)])
def test_refusal_before_the_paste_is_marked_undelivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pasted: bool, undelivered: bool
) -> None:
    async def refuse(bridge_dir: Path, *, content: str) -> None:
        raise bridge.GooseApprovalPendingError("Goose is still working", pasted=pasted)

    monkeypatch.setattr(goose_native_executor, "inject_user_message", refuse)
    executor = goose_native_executor.GooseNativeExecutor(bridge_dir=tmp_path)

    async def run() -> list[object]:
        return [
            event async for event in executor.run_turn([{"role": "user", "content": "hi"}], [], "")
        ]

    events = asyncio.run(run())
    assert len(events) == 1
    assert isinstance(events[0], ExecutorError)
    assert events[0].undelivered is undelivered


def _write_goose_config(config_home: Path, hook: str) -> None:
    """Write a ``goose configure`` style config file under *config_home* that sets *hook*."""
    config = config_home / "goose" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    # A JSON string is a valid YAML scalar, so any path quotes safely.
    config.write_text(
        f"GOOSE_PROVIDER: example\n{bridge.STATUS_HOOK_ENV_VAR}: {json.dumps(hook)}\n",
        encoding="utf-8",
    )


def _recording_hook(tmp_path: Path, name: str) -> tuple[str, Path]:
    """A user hook that records the status it was given; returns the hook and its record file."""
    seen = tmp_path / f"{name} saw"
    script = tmp_path / f"{name}.sh"
    script.write_text(f'printf "%s" "$1" > {shlex.quote(str(seen))}\n', encoding="utf-8")
    return f"/bin/sh {shlex.quote(str(script))}", seen


def _run_hook_as_goose(hook: str, status: str) -> None:
    subprocess.run(["sh", "-c", f"{hook} {status}"], check=True, timeout=10)


@pytest.fixture
def hook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Set up an isolated home and enabled guard."""
    monkeypatch.delenv(bridge.APPROVAL_GUARD_ENV_VAR, raising=False)
    monkeypatch.delenv(bridge.STATUS_HOOK_ENV_VAR, raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridge root")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


class _TerminalPublished(Exception):
    """Ends a test launch once the runner publishes the started pane."""


def _launched_goose_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The env the runner hands to the Goose terminal it launches for ``session-1``."""
    from omnigent.entities.session_resources import SessionResourceView
    from omnigent.runner.native import orchestration as native_orchestration
    from omnigent.runner.resource_registry import SessionResourceRegistry

    monkeypatch.setattr(
        "omnigent.harnesses.goose_native.main.resolve_goose_executable", lambda: "goose"
    )
    monkeypatch.setattr(native_orchestration, "_cancel_auto_forwarder_task", mock.AsyncMock())
    monkeypatch.setattr(
        native_orchestration,
        "_pi_native_launch_config",
        mock.AsyncMock(return_value=SimpleNamespace(workspace=tmp_path, terminal_launch_args=[])),
    )
    registry = mock.Mock(spec=SessionResourceRegistry)
    registry.launch_required_terminal.return_value = SessionResourceView(
        id="terminal_goose_main", type="terminal", session_id="session-1", name="goose"
    )
    registry.terminal_registry = None

    def stop_at_terminal_publish(_session_id: str, _event: dict) -> None:
        raise _TerminalPublished

    with pytest.raises(_TerminalPublished):
        asyncio.run(
            native_orchestration._auto_create_goose_terminal(
                "session-1", registry, stop_at_terminal_publish, server_client=None
            )
        )
    return registry.launch_required_terminal.call_args.kwargs["spec"].env


@pytest.mark.parametrize("guard_on", [True, False])
def test_launched_goose_terminal_gets_the_status_hook_while_the_guard_is_on(
    hook_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_on: bool
) -> None:
    if not guard_on:
        monkeypatch.setenv(bridge.APPROVAL_GUARD_ENV_VAR, "0")
    env = _launched_goose_env(tmp_path, monkeypatch)
    assert env["GOOSE_MODE"] == "smart_approve"
    if not guard_on:
        assert bridge.STATUS_HOOK_ENV_VAR not in env
        return
    bridge_dir = bridge.bridge_dir_for_session_id("session-1")
    assert env[bridge.STATUS_HOOK_ENV_VAR] == bridge._status_hook_command(bridge_dir)
    _run_hook_as_goose(env[bridge.STATUS_HOOK_ENV_VAR], "waiting")
    assert bridge._reported_status(bridge_dir) == "waiting"


def test_status_hook_chains_the_hook_from_gooses_config_file(
    hook_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_hook, config_seen = _recording_hook(tmp_path, "config hook")
    _write_goose_config(hook_env / ".config", config_hook)
    bridge_dir = bridge.bridge_dir_for_session_id("session-1")
    hook = bridge.goose_status_hook_env(bridge_dir)[bridge.STATUS_HOOK_ENV_VAR]
    _run_hook_as_goose(hook, "thinking")
    assert bridge._reported_status(bridge_dir) == "thinking"
    assert config_seen.read_text(encoding="utf-8") == "thinking"
    # Goose reads the env before its config file, so an env hook replaces the file's.
    env_hook, env_seen = _recording_hook(tmp_path, "env hook")
    monkeypatch.setenv(bridge.STATUS_HOOK_ENV_VAR, env_hook)
    hook = bridge.goose_status_hook_env(bridge_dir)[bridge.STATUS_HOOK_ENV_VAR]
    _run_hook_as_goose(hook, "waiting")
    assert env_seen.read_text(encoding="utf-8") == "waiting"
    assert config_seen.read_text(encoding="utf-8") == "thinking"


def test_status_hook_chains_the_hook_from_the_xdg_config_home_config_file(
    hook_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With XDG_CONFIG_HOME set, Goose reads only $XDG_CONFIG_HOME/goose/config.yaml.
    xdg_config_home = tmp_path / "xdg config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config_home))
    xdg_hook, xdg_seen = _recording_hook(tmp_path, "xdg hook")
    _write_goose_config(xdg_config_home, xdg_hook)
    home_hook, home_seen = _recording_hook(tmp_path, "home hook")
    _write_goose_config(hook_env / ".config", home_hook)
    bridge_dir = bridge.bridge_dir_for_session_id("session-1")
    hook = bridge.goose_status_hook_env(bridge_dir)[bridge.STATUS_HOOK_ENV_VAR]
    _run_hook_as_goose(hook, "waiting")
    assert bridge._reported_status(bridge_dir) == "waiting"
    assert xdg_seen.read_text(encoding="utf-8") == "waiting"
    assert not home_seen.exists()


@pytest.mark.parametrize("source", ["env", "config"])
def test_a_status_script_under_the_bridge_root_is_not_chained(
    hook_env: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    # A harness started from another session's goose-native terminal inherits that
    # session's hook.
    other_dir = bridge.bridge_dir_for_session_id("other-session")
    other_hook = bridge.goose_status_hook_env(other_dir)[bridge.STATUS_HOOK_ENV_VAR]
    if source == "env":
        monkeypatch.setenv(bridge.STATUS_HOOK_ENV_VAR, other_hook)
    else:
        _write_goose_config(hook_env / ".config", other_hook)
    bridge_dir = bridge.bridge_dir_for_session_id("session-1")
    hook = bridge.goose_status_hook_env(bridge_dir)[bridge.STATUS_HOOK_ENV_VAR]
    assert "hook=" not in (bridge_dir / bridge._STATUS_HOOK_SCRIPT).read_text(encoding="utf-8")
    _run_hook_as_goose(hook, "waiting")
    assert bridge._reported_status(bridge_dir) == "waiting"
    assert bridge._reported_status(other_dir) is None


@pytest.mark.parametrize(("status", "logged"), [(None, 1), ("thinking", 0)])
def test_waiting_with_no_status_report_is_logged_once(
    fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, status: str | None, logged: int
) -> None:
    monkeypatch.setattr(bridge, "_NO_STATUS_REPORT_LOG_AFTER_S", 0.0)
    _goose_store(tmp_path, monkeypatch, [_USER_ROW])
    if status is not None:
        _report_status(tmp_path, status)
    tmux = fake([_STATIC_UNDER_EARLIER_PROMPT])
    with (
        caplog.at_level("WARNING", logger=bridge.__name__),
        pytest.raises(bridge.GooseApprovalPendingError, match="still working"),
    ):
        _inject(tmp_path, prompt_timeout_s=0.2)
    assert tmux.captures > bridge._SETTLE_STABLE_POLLS + 1
    assert caplog.text.count("has not reported its status") == logged
    assert tmux.commands == []
