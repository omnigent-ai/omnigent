"""Filesystem bridge + tmux injection for the goose-native terminal harness.

The runner launches the ``goose session`` TUI in a private tmux pane and records
that pane's socket + target here via :func:`write_tmux_target`. The harness
executor then delivers Omnigent web-UI messages into the *same* pane via
:func:`inject_user_message` (tmux bracketed paste + a single Enter) — the goose
analog of the cursor-native tmux bridge. This is what wires the web-UI chat box
to the running Goose TUI (and, since the web UI embeds that pane, the message
shows in both surfaces).

Unlike cursor-native, this bridge does NOT write any vendor MCP config: Goose's
MCP "extensions" live in ``~/.config/goose/config.yaml`` (owned by the user via
``goose configure``), and Omnigent does not mutate user config in v1.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import NamedTuple

from omnigent._platform import stable_user_id
from omnigent.native.input_ready import PaneSettledProbe

#: Env var carrying the bridge dir into the harness executor process.
BRIDGE_DIR_ENV_VAR = "HARNESS_GOOSE_NATIVE_BRIDGE_DIR"
#: Set to ``0``/``false``/``no``/``off`` to turn off the tool-approval guard on
#: message injection. A rollout kill switch, default on.
APPROVAL_GUARD_ENV_VAR = "OMNIGENT_GOOSE_APPROVAL_GUARD"
_APPROVAL_GUARD_OFF_VALUES = ("0", "false", "no", "off")

_logger = logging.getLogger(__name__)

_BRIDGE_ROOT = Path(tempfile.gettempdir()) / f"omnigent-{stable_user_id()}" / "goose-native"
_TMUX_FILE = "tmux.json"
_TMUX_READY_TIMEOUT_S = 30.0
_TMUX_SEND_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.2
_PASTE_SETTLE_S = 0.3
# Prefix of the per-delivery tmux paste buffer. Each delivery loads its own buffer,
# so overlapping deliveries can't paste each other's text.
_PASTE_BUFFER = "omnigent-goose-paste"
# How long to wait for the pasted text to become visible in the pane before
# sending Enter — submitting before the TUI commits the paste folds the Enter
# into the paste as a newline and the message sits unsent.
_PASTE_COMMIT_TIMEOUT_S = 5.0
# Goose emits no fixed ready-prompt sentinel; readiness is detected by the pane
# settling (no byte changes across consecutive captures). This many stable polls
# in a row marks the input box ready. See KTD3 / R2 in the plan — refine with a
# concrete idle marker once observed against a live `goose session`.
_SETTLE_STABLE_POLLS = 3
# The runner fails a turn that makes no progress for HARNESS_TURN_TIMEOUT_S
# (default 3600 s). The guarded wait for Goose's input prompt stops at half of it,
# so a refusal is reported before the watchdog gives up on the turn.
_TURN_IDLE_TIMEOUT_ENV_VAR = "HARNESS_TURN_TIMEOUT_S"
_DEFAULT_TURN_IDLE_TIMEOUT_S = 3600.0
# tmux send-keys arguments per call when deleting typed text.
_BACKSPACE_BATCH = 200
# Records the Goose turn the web UI's Stop interrupted, which may end without the
# final reply the session store's turn-end rule looks for.
_INTERRUPT_FILE = "goose_interrupt.json"
# Scrollback read with the screen when checking a typed draft, so a draft taller than
# the pane keeps its prompt row in view. tmux's default history-limit.
_DRAFT_HISTORY_LINES = 2000
# The narrowest pane a draft is assumed to wrap in, to size its scrollback read.
_DRAFT_MIN_WRAP_COLUMNS = 20
# Goose runs the command in GOOSE_STATUS_HOOK as ``sh -c "<hook> <status>"`` on a
# background thread: ``thinking`` when a turn starts and ``waiting`` just before it
# reads input. The harness points it at a fixed script it writes into the bridge dir,
# which records the last status for the web-message guard.
STATUS_HOOK_ENV_VAR = "GOOSE_STATUS_HOOK"
_STATUS_HOOK_SCRIPT = "goose_status_hook.sh"
_STATUS_FILE = "goose_status"
_STATUS_WAITING = "waiting"
_STATUS_THINKING = "thinking"
# Goose stores a row's created_timestamp in whole seconds, so a status report counts as
# newer than a row only once it is this much newer than the row's stamp.
_STORE_STAMP_RESOLUTION_S = 1.0
# A delivery held this long with no status report from Goose logs that once; the hold
# then lasts until the session store shows the turn ended, or the delivery's bound.
_NO_STATUS_REPORT_LOG_AFTER_S = 10.0
# The store-unreadable warning is logged once per process, not per message.
_store_warning_logged = False


class GooseApprovalPendingError(RuntimeError):
    """A message could not be delivered while the input was unavailable."""

    def __init__(self, reason: str, *, pasted: bool = False) -> None:
        super().__init__(reason)
        self.pasted = pasted


# Goose's input prompt at column 0, then any draft text. Every release the harness
# admits (1.38 and later) reads input with ``readline("> ")`` whatever the terminal
# reports, so the form is fixed; an empty prompt shows the hint ``Enter to send ·
# Ctrl+J newline`` after it. ``( O)>`` appears only inside the banner. tmux trims the
# space after an empty prompt.
_INPUT_PROMPT_RE = re.compile(r"^>(?: |$)")
# A live cliclack question starts with the active-step glyph (``◆``, or ``*`` in
# cliclack's ASCII fallback). Answered questions show ``◇`` and typed text shows none.
_LIVE_QUESTION_RE = re.compile(r"^[\s│]*[◆*]\s")
# Blank lines and cliclack's closing bar, which may follow the selector rows.
_SELECTOR_FILLER_RE = re.compile(r"[\s│└]*")


def approval_guard_enabled() -> bool:
    """Whether message injection waits for Goose's idle input prompt."""
    raw = os.environ.get(APPROVAL_GUARD_ENV_VAR, "1")
    return raw.strip().lower() not in _APPROVAL_GUARD_OFF_VALUES


def _prompt_wait_timeout_s() -> float:
    """Bound on the wait for Goose's input prompt, below the runner's idle watchdog."""
    try:
        watchdog_s = float(
            os.environ.get(_TURN_IDLE_TIMEOUT_ENV_VAR, _DEFAULT_TURN_IDLE_TIMEOUT_S)
        )
    except ValueError:
        watchdog_s = _DEFAULT_TURN_IDLE_TIMEOUT_S
    if watchdog_s <= 0:
        watchdog_s = _DEFAULT_TURN_IDLE_TIMEOUT_S
    return watchdog_s / 2


def _refuse(reason: str, *, pasted: bool = False) -> GooseApprovalPendingError:
    # The reason is fixed text; pane contents are never logged.
    _logger.warning("goose-native: did not deliver a web message: %s", reason)
    return GooseApprovalPendingError(reason, pasted=pasted)


# Rows of the latest turn read at most; a longer turn counts as still running.
_MAX_CURRENT_TURN_ROWS = 2048
_CURRENT_TURN_ROWS_SQL = (
    "SELECT id, role, content_json, {stamp} FROM messages WHERE session_id = ? AND id >= COALESCE("
    "(SELECT MAX(id) FROM messages WHERE session_id = ? AND role = 'user'), 0) ORDER BY id LIMIT ?"
)
_CURRENT_TURN_ROWS_WITH_STAMP_SQL = _CURRENT_TURN_ROWS_SQL.format(stamp="created_timestamp")
_CURRENT_TURN_ROWS_WITHOUT_STAMP_SQL = _CURRENT_TURN_ROWS_SQL.format(stamp="NULL")
_LATEST_ROW_SQL = (
    "SELECT id, role, content_json, {stamp} FROM messages WHERE session_id = ? "
    "ORDER BY id DESC LIMIT 1"
)


class _CurrentTurnRows(NamedTuple):
    """The first rows of Goose's latest turn, and its latest row."""

    #: The turn's user row and the rows after it, at most :data:`_MAX_CURRENT_TURN_ROWS`.
    rows: list[tuple[int, str, str, float | None]]
    #: The turn has more rows than were read.
    truncated: bool
    #: The session's latest row, read separately when ``truncated``.
    latest: tuple[int, str, str, float | None] | None


def _read_current_turn_rows(db_path: Path, goose_session_id: str) -> _CurrentTurnRows | None:
    """Rows of Goose's latest turn: its user row and what follows, bounded; ``None`` on error.

    Each row carries its ``created_timestamp`` (Unix seconds), or ``None`` when the
    store has no such column.
    """
    # Lazy import: keeps the forwarder's HTTP client out of the bridge's import path.
    from omnigent.harnesses.goose_native.forwarder import _connect_ro

    if not db_path.is_file():
        return None
    con = _connect_ro(db_path)
    if con is None:
        return None
    try:
        columns = {column[1] for column in con.execute("PRAGMA table_info(messages)")}
        stamp = "created_timestamp" if "created_timestamp" in columns else "NULL"
        query = (
            _CURRENT_TURN_ROWS_WITH_STAMP_SQL
            if stamp != "NULL"
            else _CURRENT_TURN_ROWS_WITHOUT_STAMP_SQL
        )
        rows = con.execute(
            query, (goose_session_id, goose_session_id, _MAX_CURRENT_TURN_ROWS + 1)
        ).fetchall()
        if len(rows) <= _MAX_CURRENT_TURN_ROWS:
            return _CurrentTurnRows(rows=rows, truncated=False, latest=rows[-1] if rows else None)
        latest = con.execute(_LATEST_ROW_SQL.format(stamp=stamp), (goose_session_id,)).fetchone()
        return _CurrentTurnRows(rows=rows[:_MAX_CURRENT_TURN_ROWS], truncated=True, latest=latest)
    except sqlite3.Error:
        return None
    finally:
        con.close()


class _GooseTurn(NamedTuple):
    """Goose's latest turn as its session store records it."""

    open: bool
    #: Id of the turn's latest row.
    row: int
    #: Seconds since the latest row was written, when the store records it.
    row_age_s: float | None
    #: The user's row is the turn's only row: Goose has written nothing since.
    awaiting_reply: bool


def _row_age_s(stamp: object) -> float | None:
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return None
    age = time.time() - stamp
    # A stamp in the future (clock skew, another unit) can't date the row.
    return age if age >= 0 else None


def _goose_turn_open(bridge_dir: Path) -> _GooseTurn | None:
    """Whether Goose's latest turn is still running, by the forwarder's turn-end rule.

    The forwarder ends a turn on an assistant reply with no tool calls outstanding,
    read from Goose's session store. A turn the web UI's Stop interrupted also counts
    as ended. Returns ``None`` when the store can't say: the forwarder has not
    resolved the Goose session yet, or the store is unreadable.
    """
    global _store_warning_logged
    # Lazy import: keeps the forwarder's HTTP client out of the bridge's import path.
    from omnigent.harnesses.goose_native import forwarder

    goose_session_id = forwarder._read_state(bridge_dir).goose_session_id
    if goose_session_id is None:
        return None
    current = _read_current_turn_rows(forwarder.default_sessions_db(), goose_session_id)
    if current is None:
        if not _store_warning_logged:
            _logger.warning(
                "goose-native: could not read the goose session store; using the screen alone"
            )
            _store_warning_logged = True
        return None
    rows = current.rows
    if not rows or current.latest is None:
        return _GooseTurn(open=False, row=0, row_age_s=None, awaiting_reply=False)
    latest_row, latest_role, _, latest_stamp = current.latest
    age_s = _row_age_s(latest_stamp)
    if rows[0][1] == "user" and rows[0][0] == _interrupted_turn(bridge_dir):
        return _GooseTurn(open=False, row=latest_row, row_age_s=age_s, awaiting_reply=False)
    if current.truncated:
        # Too long to replay: the turn counts as running, never as permission to paste.
        return _GooseTurn(open=True, row=latest_row, row_age_s=age_s, awaiting_reply=False)
    turn = forwarder._TurnState()
    completed = False
    for msg_id, role, content_json, _stamp in rows:
        if role == "user":
            continue
        items = forwarder._message_to_items(msg_id, role, content_json, "", "turn")
        # Item-less scaffolding rows don't reopen a turn whose final reply landed.
        completed = forwarder._row_completes_turn(turn, role, items) or (completed and not items)
    return _GooseTurn(
        open=not completed,
        row=latest_row,
        row_age_s=age_s,
        awaiting_reply=len(rows) == 1 and latest_role == "user",
    )


def _reported_status(bridge_dir: Path) -> str | None:
    """The status Goose last reported through its status hook; ``None`` if it hasn't."""
    try:
        return (bridge_dir / _STATUS_FILE).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _status_report_age_s(bridge_dir: Path) -> float | None:
    """Seconds since Goose last reported its status; ``None`` if it hasn't."""
    try:
        return time.time() - (bridge_dir / _STATUS_FILE).stat().st_mtime
    except OSError:
        return None


def _reported_after_latest_row(bridge_dir: Path, turn: _GooseTurn) -> bool:
    """Whether Goose's last status report is newer than the turn's latest stored row.

    The report is cleared before each delivery submits, so a ``waiting`` report newer
    than the latest row means Goose went idle after writing it: the turn died part-way
    (a Ctrl-C or a provider error keeps Goose's closing message in memory only).
    """
    report_age_s = _status_report_age_s(bridge_dir)
    if turn.row_age_s is None or report_age_s is None:
        return False
    return report_age_s < turn.row_age_s - _STORE_STAMP_RESOLUTION_S


def _reported_in_latest_row_second(bridge_dir: Path, turn: _GooseTurn) -> bool:
    """Whether Goose's last report falls in the same whole second as the turn's latest row.

    Rows are stamped to the second, so such a report may be older or newer than the row;
    the stamps alone can't order them.
    """
    report_age_s = _status_report_age_s(bridge_dir)
    if turn.row_age_s is None or report_age_s is None:
        return False
    return turn.row_age_s - _STORE_STAMP_RESOLUTION_S <= report_age_s <= turn.row_age_s


def _draft_history_lines(typed: str) -> int:
    """Scrollback lines a capture needs to keep the prompt row of *typed* in view."""
    return _DRAFT_HISTORY_LINES + typed.count("\n") + len(typed) // _DRAFT_MIN_WRAP_COLUMNS


def _forget_reported_status(bridge_dir: Path) -> None:
    """Drop Goose's last report before a delivery submits, so only a later one counts."""
    with contextlib.suppress(OSError):
        (bridge_dir / _STATUS_FILE).unlink()


def _interrupted_turn(bridge_dir: Path) -> int | None:
    try:
        value = json.loads((bridge_dir / _INTERRUPT_FILE).read_text(encoding="utf-8")).get(
            "user_row_id"
        )
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, int) else None


def _record_interrupted_turn(bridge_dir: Path) -> None:
    """Mark Goose's latest turn as interrupted, so a waiting message need not wait it out."""
    # Lazy import: keeps the forwarder's HTTP client out of the bridge's import path.
    from omnigent.harnesses.goose_native import forwarder

    goose_session_id = forwarder._read_state(bridge_dir).goose_session_id
    if goose_session_id is None:
        return
    current = _read_current_turn_rows(forwarder.default_sessions_db(), goose_session_id)
    rows = current.rows if current is not None else []
    if not rows or rows[0][1] != "user":
        return
    tmp = bridge_dir / (_INTERRUPT_FILE + ".tmp")
    with contextlib.suppress(OSError):
        tmp.write_text(json.dumps({"user_row_id": rows[0][0]}), encoding="utf-8")
        os.replace(tmp, bridge_dir / _INTERRUPT_FILE)


def _selector_live(pane: str) -> bool:
    """Whether *pane* ends in a live tool-approval selector.

    Answered prompts stay on screen above later output, so only the last question
    counts: it must carry cliclack's active glyph, and everything after it must be
    selector rows offering both ``Allow`` and ``Deny``. Text typed into the input
    box has no glyph, so a draft that mentions Allow/Deny never looks live.
    """
    # Lazy import: permissions imports this module.
    from omnigent.harnesses.goose_native.permissions import (
        _CLICLACK_PREFIX_RE,
        _ITEM_LABELS,
        _PROMPT_RE,
    )

    lines = pane.splitlines()
    question = next((i for i in reversed(range(len(lines))) if _PROMPT_RE.search(lines[i])), None)
    if question is None or not _LIVE_QUESTION_RE.match(lines[question]):
        return False
    labels: set[str] = set()
    for line in lines[question + 1 :]:
        if _SELECTOR_FILLER_RE.fullmatch(line):
            continue
        row = _CLICLACK_PREFIX_RE.sub("", line).strip()
        label = next((label for label in _ITEM_LABELS if row.startswith(label)), None)
        if label is None:
            return False
        labels.add(label)
    return {"Allow", "Deny"} <= labels


def _input_prompt_visible(pane: str) -> bool:
    """Whether Goose's input prompt is on screen: its last prompt line plus any draft."""
    return any(_INPUT_PROMPT_RE.match(line) for line in pane.splitlines())


def _input_prompt_at_bottom(pane: str) -> bool:
    """Whether the newest prompt line is the last thing on screen, as Goose's idle input is.

    A prompt line with output under it belongs to an earlier message, so it shows
    nothing about Goose reading input now.
    """
    split = _split_at_input_prompt(pane)
    return split is not None and all(not line.strip() for line in split[1][1:])


def _split_at_input_prompt(pane: str) -> tuple[list[str], list[str]] | None:
    """Split *pane* into the lines above its last input prompt and the prompt onwards."""
    lines = pane.rstrip("\n").splitlines()
    prompt = next(
        (i for i in reversed(range(len(lines))) if _INPUT_PROMPT_RE.match(lines[i])), None
    )
    return None if prompt is None else (lines[:prompt], lines[prompt:])


def _without_whitespace(text: str) -> str:
    # Wrapping and line-break rendering only move whitespace.
    return "".join(text.split())


def _draft_from_row_is(lines: list[str], row: int, wanted: str) -> bool:
    """Whether the prompt row *row* of *lines* and everything under it hold exactly *wanted*."""
    draft = _INPUT_PROMPT_RE.sub("", "\n".join(lines[row:]), count=1)
    return _without_whitespace(draft) == wanted


def _only_typed_text_changed(idle_pane: str, pane: str, typed: str) -> bool:
    """Whether *pane* differs from the idle capture taken before the paste only by *typed*.

    A message whose own text reads like a selector then can't hold its own Enter: a
    real selector adds lines that are not the typed text. The draft starts at the
    idle capture's prompt row, found in *pane* by the unchanged lines above it, so a
    prompt-like line inside the draft doesn't split it. *pane* may include
    scrollback, which keeps the prompt row of a draft taller than the screen.
    """
    idle = _split_at_input_prompt(idle_pane)
    if idle is None:
        return False
    above, _ = idle
    lines = pane.rstrip("\n").splitlines()
    wanted = _without_whitespace(typed)
    for row in range(len(lines)):
        if not _INPUT_PROMPT_RE.match(lines[row]):
            continue
        # A long draft can scroll lines above the prompt out of the capture, but not change them.
        kept = min(row, len(above))
        if lines[row - kept : row] != above[len(above) - kept :]:
            continue
        if _draft_from_row_is(lines, row, wanted):
            return True
    return False


def _prompt_holds_only_typed_text(pane: str, typed: str) -> bool:
    """Whether a prompt row in *pane* holds exactly *typed*, with nothing under it.

    Rows are tried from the bottom up, so a line of the message that starts like a
    prompt doesn't hide the draft's own prompt row. Output drawn under the typed text
    never matches.
    """
    lines = pane.rstrip("\n").splitlines()
    wanted = _without_whitespace(typed)
    return any(
        _INPUT_PROMPT_RE.match(lines[row]) and _draft_from_row_is(lines, row, wanted)
        for row in reversed(range(len(lines)))
    )


def _pane_state(pane: str | None) -> str:
    """Classify a capture as ``"unreadable"``, ``"selector"``, ``"prompt"`` or ``"busy"``."""
    if pane is None:
        return "unreadable"
    if _selector_live(pane):
        return "selector"
    return "prompt" if _input_prompt_visible(pane) else "busy"


async def _capture_state(socket_path: str, tmux_target: str) -> tuple[str | None, str]:
    pane = await asyncio.to_thread(_capture_pane_or_none, socket_path, tmux_target)
    return pane, _pane_state(pane)


async def _wait_for_input_prompt(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    deadline: float,
    unreadable_timeout_s: float,
    pasted: bool = False,
    history_lines: int = 0,
) -> str:
    """Return the idle capture once Goose's turn has ended and its input prompt is settled.

    The session store decides first: a turn ends on the forwarder's turn-end rule,
    when the user's row is its only row and Goose reported ``waiting``, when Goose
    reported ``waiting`` after the turn's latest row, or when it reported ``waiting``
    in that row's second with a settled prompt at the bottom. A turn the store shows
    open is held however quiet it is, and a ``thinking`` report always holds. When the
    store can't say, Goose's last report decides, else only a prompt line at the
    bottom of the screen counts. A settled prompt with no live selector is always
    required. With *history_lines*, a screen showing no prompt is also read with that
    much scrollback, where a draft taller than the screen keeps its prompt row.
    Refuses at *deadline* (event-loop time), or once the pane is unreadable for
    *unreadable_timeout_s* in a row.
    """
    # Lazy import: keeps the forwarder's HTTP client out of the bridge's import path.
    from omnigent.harnesses.goose_native.forwarder import (
        _STALLED_TURN_IDLE_S,
    )

    loop = asyncio.get_running_loop()
    waiting_since = loop.time()
    unreadable_since: float | None = None
    previous: str | None = None
    stable = 0
    warned = False
    no_report_logged = False
    stall_logged = False
    store_row: int | None = None
    store_row_since = loop.time()
    while True:
        pane, state = await _capture_state(socket_path, tmux_target)
        if state == "busy" and history_lines > 0:
            history = await asyncio.to_thread(
                _capture_pane_or_none, socket_path, tmux_target, history_lines
            )
            if history is not None and _pane_state(history) == "prompt":
                state = "prompt"
        now = loop.time()
        if state == "unreadable":
            if not await asyncio.to_thread(_session_alive, socket_path, tmux_target):
                raise _refuse(
                    "goose exited before the message could be sent; the message was not sent",
                    pasted=pasted,
                )
            unreadable_since = now if unreadable_since is None else unreadable_since
            if now - unreadable_since >= unreadable_timeout_s:
                raise _refuse(
                    "could not read the goose screen to check for its input prompt; "
                    "the message was not sent",
                    pasted=pasted,
                )
        else:
            unreadable_since = None
        stable = stable + 1 if pane is not None and pane == previous else 0
        previous = pane
        if state == "prompt" and stable >= _SETTLE_STABLE_POLLS and pane is not None:
            turn = await asyncio.to_thread(_goose_turn_open, bridge_dir)
            status = await asyncio.to_thread(_reported_status, bridge_dir)
            if status == _STATUS_THINKING:
                # Goose says a turn is running, whatever the store or the screen shows.
                pass
            elif turn is None:
                # The store can't say: Goose's own report decides once it has made one.
                # With none, only a prompt line at the bottom counts: one with output
                # under it belongs to an earlier message.
                if status == _STATUS_WAITING or (status is None and _input_prompt_at_bottom(pane)):
                    return pane
            elif not turn.open:
                return pane
            elif turn.awaiting_reply and status == _STATUS_WAITING:
                # Goose 1.38 stores a tool's request only with its result, so the user's
                # row alone can also be a running tool; Goose's ``waiting`` report tells
                # them apart. /plan, /prompt and /compact never report ``thinking``, so
                # the report alone doesn't replace the checks above.
                _logger.info(
                    "goose-native: goose's turn has no reply and goose is waiting for input; "
                    "treating it as ended"
                )
                return pane
            elif status == _STATUS_WAITING and await asyncio.to_thread(
                _reported_after_latest_row, bridge_dir, turn
            ):
                _logger.info(
                    "goose-native: goose reported waiting for input after its latest stored "
                    "row; treating its turn as ended"
                )
                return pane
            elif (
                status == _STATUS_WAITING
                and _input_prompt_at_bottom(pane)
                and await asyncio.to_thread(_reported_in_latest_row_second, bridge_dir, turn)
            ):
                # A turn that died within a second of its last row gives a report the stamps
                # can't order, so the settled screen decides: a prompt with nothing under it
                # is Goose reading input now.
                _logger.info(
                    "goose-native: goose reported waiting in the second of its latest stored row "
                    "and its prompt is settled at the bottom; treating its turn as ended"
                )
                return pane
            else:
                if (
                    status is None
                    and not no_report_logged
                    and now - waiting_since >= _NO_STATUS_REPORT_LOG_AFTER_S
                ):
                    _logger.warning(
                        "goose-native: a web message is waiting for goose's turn to end and "
                        "goose has not reported its status; it is held until the session "
                        "store shows the turn ended"
                    )
                    no_report_logged = True
                if turn.row != store_row:
                    # Count from the row's own write time when the store records it.
                    store_row, store_row_since = turn.row, now - (turn.row_age_s or 0.0)
                store_idle_s = now - store_row_since
                if store_idle_s >= _STALLED_TURN_IDLE_S and not stall_logged:
                    # A tool can run this long without a new row, so the turn stays open.
                    _logger.warning(
                        "goose-native: goose's session store has had no new row for %.0f s; "
                        "the web message stays held until the turn ends",
                        store_idle_s,
                    )
                    stall_logged = True
        if state == "busy" and stable >= _SETTLE_STABLE_POLLS and not warned:
            # Settled with neither a prompt nor a selector: an unrecognised screen.
            _logger.warning(
                "goose-native: the goose screen settled without a recognised input prompt; waiting"
            )
            warned = True
        if now >= deadline:
            if state == "selector":
                if not await asyncio.to_thread(_session_alive, socket_path, tmux_target):
                    raise _refuse(
                        "goose exited while waiting for a tool approval; the message was not sent",
                        pasted=pasted,
                    )
                raise _refuse(
                    "goose is waiting for a tool approval; the message was not sent", pasted=pasted
                )
            raise _refuse(
                "Goose is still working; the message was not sent. "
                "Send it again once Goose is idle.",
                pasted=pasted,
            )
        await asyncio.sleep(_POLL_INTERVAL_S)


async def _clear_typed_text(socket_path: str, tmux_target: str, length: int) -> None:
    """Delete *length* typed characters; BSpace also joins lines, unlike C-a/C-k."""
    for start in range(0, length, _BACKSPACE_BATCH):
        count = min(_BACKSPACE_BATCH, length - start)
        await asyncio.to_thread(
            _run_tmux, socket_path, "send-keys", "-t", tmux_target, *(["BSpace"] * count)
        )


async def _hold_enter_until_input_ready(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    idle_pane: str,
    typed: str,
    typed_length: int,
    timeout_s: float,
    deadline: float,
) -> None:
    """Return when Enter is safe to send; raise, with Enter unsent, otherwise.

    Enter is safe only while the screen is *idle_pane* with the typed text in its
    input prompt and nothing else new; a selector made only of the typed text is the
    message itself. Anything else means Goose started working while the text was
    typed: a live selector would take the Enter as Allow, and a busy pane buffers it
    for whatever reads input next. The Enter is then held until Goose is back at its
    idle input prompt and that prompt holds the typed text with nothing under it,
    within the delivery's *deadline*. A failed capture is retried for *timeout_s*;
    if the pane stays unreadable the typed text is deleted before refusing.
    """
    loop = asyncio.get_running_loop()
    unreadable_deadline = loop.time() + timeout_s
    while True:
        pane, state = await _capture_state(socket_path, tmux_target)
        if pane is not None:
            break
        if loop.time() >= unreadable_deadline:
            if not await asyncio.to_thread(_session_alive, socket_path, tmux_target):
                raise _refuse(
                    "goose exited after the message was typed; the message was not sent",
                    pasted=True,
                )
            await _clear_typed_text(socket_path, tmux_target, typed_length)
            raise _refuse(
                "could not read the goose screen after typing the message; "
                "it was cleared and not sent",
                pasted=True,
            )
        await asyncio.sleep(_POLL_INTERVAL_S)
    # With scrollback, a draft taller than the screen keeps its prompt row in view.
    history = await asyncio.to_thread(
        _capture_pane_or_none, socket_path, tmux_target, _draft_history_lines(typed)
    )
    if _only_typed_text_changed(idle_pane, history or pane, typed):
        return
    _logger.warning(
        "goose-native: %s while a web message was typed; holding Enter",
        "a tool approval appeared" if state == "selector" else "the goose screen changed",
    )
    while True:
        try:
            await _wait_for_input_prompt(
                bridge_dir,
                socket_path,
                tmux_target,
                deadline=deadline,
                unreadable_timeout_s=timeout_s,
                pasted=True,
                history_lines=_draft_history_lines(typed),
            )
        except GooseApprovalPendingError as exc:
            # Keys are never sent while a selector may be live, so the text stays typed.
            raise GooseApprovalPendingError(
                f"{exc} (it is still typed in the goose input box)", pasted=True
            ) from exc
        # The store or a report can say a turn ended before the screen does; Enter goes
        # only once the newest prompt holds the typed text and nothing is drawn under it.
        history = await asyncio.to_thread(
            _capture_pane_or_none, socket_path, tmux_target, _draft_history_lines(typed)
        )
        if history is not None and _prompt_holds_only_typed_text(history, typed):
            return
        if loop.time() >= deadline:
            raise GooseApprovalPendingError(
                "goose's input prompt does not show the typed message alone; it was not sent "
                "(it is still typed in the goose input box)",
                pasted=True,
            )
        await asyncio.sleep(_POLL_INTERVAL_S)


def bridge_dir_for_session_id(session_id: str) -> Path:
    """Return the per-session bridge dir, e.g. ``/tmp/omnigent-<uid>/goose-native/<hash>``."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def bridge_root() -> Path:
    """Return the configured goose-native bridge root."""
    return _BRIDGE_ROOT


def _ensure_dir(path: Path) -> None:
    """Create *path* (and parents) with owner-only permissions."""
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def _status_hook_command(bridge_dir: Path) -> str:
    """The GOOSE_STATUS_HOOK value that runs the harness's script in *bridge_dir*."""
    return f"/bin/sh {shlex.quote(str(bridge_dir / _STATUS_HOOK_SCRIPT))}"


def _write_status_hook(bridge_dir: Path, chained_hook: str | None) -> str:
    """Write the status-hook script into *bridge_dir*; return the GOOSE_STATUS_HOOK value.

    The script is fixed text run by ``/bin/sh``, so it needs no exec bit and looks
    nothing up on PATH: it records Goose's status with a shell builtin, then runs
    *chained_hook* (the user's own hook) the way Goose would have.
    """
    lines = [
        "#!/bin/sh",
        "# Written by Omnigent: records Goose's status for web-message delivery.",
        f"printf '%s\\n' \"$1\" > {shlex.quote(str(bridge_dir / _STATUS_FILE))}",
    ]
    if chained_hook:
        lines += [f"hook={shlex.quote(chained_hook)}", 'exec /bin/sh -c "$hook $1"']
    tmp = bridge_dir / (_STATUS_HOOK_SCRIPT + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, bridge_dir / _STATUS_HOOK_SCRIPT)
    return _status_hook_command(bridge_dir)


def _goose_config_file() -> Path:
    """Goose's own config file, which ``goose configure`` writes; honors XDG_CONFIG_HOME."""
    # Lazy import: goose_auth pulls in the harness installer, needed only at launch.
    from omnigent.onboarding.goose_auth import goose_config_path

    return goose_config_path()


def _users_status_hook() -> str | None:
    """The GOOSE_STATUS_HOOK Goose would run without the harness.

    That is the env's, else the one in Goose's config file. The config file is
    only parsed as data; its hook runs only from the harness's script, as Goose
    itself would have run it.
    """
    hook = os.environ.get(STATUS_HOOK_ENV_VAR, "").strip()
    if hook:
        return hook
    try:
        text = _goose_config_file().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    # Lazy import: only the terminal launch reads Goose's config.
    import yaml

    try:
        config = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    value = config.get(STATUS_HOOK_ENV_VAR) if isinstance(config, dict) else None
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _runs_a_bridge_status_script(hook: str) -> bool:
    """Whether *hook* runs any session's status script under the bridge root.

    Chaining another session's script would record this session's status as that
    session's, and chaining this session's own script would call itself.
    """
    roots = {str(bridge_root()), os.path.realpath(bridge_root())}
    if _STATUS_HOOK_SCRIPT in hook and any(r in hook for r in roots):
        return True
    try:
        words = shlex.split(hook)
    except ValueError:
        words = hook.split()
    return any(
        Path(word).name == _STATUS_HOOK_SCRIPT
        and any(Path(os.path.realpath(word)).is_relative_to(r) for r in roots)
        for word in words
    )


def goose_status_hook_env(bridge_dir: Path) -> dict[str, str]:
    """The ``GOOSE_STATUS_HOOK`` override for Goose's terminal while the guard is on, else ``{}``.

    Points Goose at the harness's status script in *bridge_dir*, which then runs the
    user's own hook (see :func:`_users_status_hook`) unless that hook is a status
    script under the bridge root.
    """
    if not approval_guard_enabled():
        return {}
    _ensure_dir(bridge_dir)
    user_hook = _users_status_hook()
    chained = user_hook if user_hook and not _runs_a_bridge_status_script(user_hook) else None
    return {STATUS_HOOK_ENV_VAR: _write_status_hook(bridge_dir, chained)}


def build_goose_native_spawn_env(
    session_id: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, str]:
    """Build the ``HARNESS_GOOSE_NATIVE_*`` + ``GOOSE_*`` env the terminal reads.

    Sets the bridge dir (for the harness executor), points ``GOOSE_STATUS_HOOK`` at
    the harness's status-hook script (chaining any hook already in the env) while the
    approval guard is on, forces the ANSI theme so the
    pane is cheaper to scrape, and — since ``goose session`` exposes no
    ``--provider``/``--model`` flags — pins the provider/model via env when the
    caller resolved them. A pasted/keyring credential the user already configured
    via ``goose configure`` is left untouched.

    :param session_id: The Omnigent session id (keys the bridge dir).
    :param provider: Optional ``GOOSE_PROVIDER`` override.
    :param model: Optional ``GOOSE_MODEL`` override.
    :returns: Env-var overrides for the terminal spawn.
    """
    bridge_dir = bridge_dir_for_session_id(session_id)
    _ensure_dir(bridge_dir)
    env: dict[str, str] = {
        BRIDGE_DIR_ENV_VAR: str(bridge_dir),
        # 8-color ANSI output is far easier to strip than the default truecolor
        # bat-highlighted rendering when capturing the pane.
        "GOOSE_CLI_THEME": "ansi",
    }
    env.update(goose_status_hook_env(bridge_dir))
    if provider:
        env["GOOSE_PROVIDER"] = provider
    if model:
        env["GOOSE_MODEL"] = model
    return env


def write_tmux_target(
    bridge_dir: Path,
    *,
    socket_path: Path,
    tmux_target: str,
    pid: int | None = None,
) -> None:
    """Advertise the tmux socket + target for the running Goose terminal."""
    _ensure_dir(bridge_dir)
    payload: dict[str, object] = {
        "socket_path": str(socket_path),
        "tmux_target": tmux_target,
        "updated_at": time.time(),
    }
    if pid is not None:
        payload["pid"] = pid
    tmp = bridge_dir / (_TMUX_FILE + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, bridge_dir / _TMUX_FILE)


def read_tmux_info(bridge_dir: Path) -> dict[str, str] | None:
    """Return ``{socket_path, tmux_target}`` from ``tmux.json``, or ``None``."""
    try:
        raw = (bridge_dir / _TMUX_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    socket_path = data.get("socket_path")
    tmux_target = data.get("tmux_target")
    if (
        isinstance(socket_path, str)
        and socket_path
        and isinstance(tmux_target, str)
        and tmux_target
    ):
        return {"socket_path": socket_path, "tmux_target": tmux_target}
    return None


def _wait_for_tmux_info(bridge_dir: Path, *, timeout_s: float) -> dict[str, str]:
    """Block until ``tmux.json`` is advertised, or raise on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        info = read_tmux_info(bridge_dir)
        if info is not None:
            return info
        time.sleep(_POLL_INTERVAL_S)
    raise RuntimeError(f"goose-native tmux target was not advertised within {timeout_s:.0f}s")


def _run_tmux(socket_path: str, *args: str) -> None:
    """Invoke ``tmux -S <socket> <args...>`` and raise on failure."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"tmux command timed out after {_TMUX_SEND_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "<no output>"
        raise RuntimeError(f"tmux command failed (rc={proc.returncode}): {detail}")


def _capture_pane_or_none(
    socket_path: str, tmux_target: str, history_lines: int = 0
) -> str | None:
    """Capture the visible pane, after up to *history_lines* of scrollback; ``None`` on failure."""
    history = ["-S", f"-{history_lines}"] if history_lines > 0 else []
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "capture-pane", "-p", *history, "-t", tmux_target],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _capture_pane(socket_path: str, tmux_target: str) -> str:
    """Capture the visible pane contents; ``""`` on any failure (treat as not-ready)."""
    return _capture_pane_or_none(socket_path, tmux_target) or ""


def _typed_text(text: str) -> str:
    """*text* as its paste types it: line breaks as LF, tabs kept, other controls dropped."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in normalized if ch in "\n\t" or unicodedata.category(ch) != "Cc")


def _paste_payload_bytes(text: str) -> bytes:
    r"""Encode text for ``tmux load-buffer``: line breaks → CR, tabs kept, other
    control bytes dropped (a stray ESC would close the bracketed-paste early)."""
    return _typed_text(text).replace("\n", "\r").encode("utf-8")


def _session_alive(socket_path: str, tmux_target: str) -> bool:
    """Return whether the tmux session/pane still exists (the TUI is running)."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "has-session", "-t", tmux_target],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def _submit_needle(content: str) -> str:
    """A stable single-line substring used to confirm the paste rendered in the pane.

    Anchored to the LAST qualifying line, not the first: the tail of a freshly
    pasted message is far less likely to already be visible in the pane (a prior
    turn's echo, scrollback) than its opening line, so matching it is a tighter
    signal that *this* paste committed before we send Enter.
    """
    for line in reversed(content.splitlines()):
        stripped = line.strip()
        if len(stripped) >= 4:
            return stripped[:24]
    stripped = content.strip()
    return stripped[:24] if len(stripped) >= 4 else ""


def _settle_pane(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
    """Best-effort wait until the Goose input box is ready to receive a paste.

    Goose emits no fixed idle marker, so readiness is detected by the pane
    settling: the captured contents stop changing for :data:`_SETTLE_STABLE_POLLS`
    consecutive polls (no spinner churn, no streaming output). Falls through after
    the timeout (mid-turn steering may never fully settle) rather than raising.
    """
    deadline = time.monotonic() + timeout_s
    previous = _capture_pane(socket_path, tmux_target)
    stable = 0
    while time.monotonic() < deadline:
        time.sleep(_POLL_INTERVAL_S)
        current = _capture_pane(socket_path, tmux_target)
        if current and current == previous:
            stable += 1
            if stable >= _SETTLE_STABLE_POLLS:
                return
        else:
            stable = 0
        previous = current


def _guarded_paste_text(content: str) -> str:
    r"""The text typed by a guarded delivery: no trailing line break.

    cliclack reads LF as Enter as well as CR, so interior line breaks stay CRs
    (flattening them would merge a multi-line message), but nothing follows the last
    line. A trailing backslash is padded so it can't escape the submitting Enter.
    """
    text = content.rstrip("\r\n")
    return text + " " if text.endswith("\\") else text


def _typed_length(payload: bytes) -> int:
    """Characters a paste of *payload* types into the input box."""
    return len(payload.decode("utf-8"))


def _type_message(bridge_dir: Path, socket_path: str, tmux_target: str, payload: bytes) -> None:
    """Clear any leftover draft, then paste *payload* through a per-delivery buffer."""
    # Clear any leftover draft: Home (C-a) + kill-to-end (C-k).
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-a")
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-k")
    with tempfile.NamedTemporaryFile(
        dir=bridge_dir, prefix="paste_", suffix=".bin", delete=False
    ) as paste_file:
        paste_file.write(payload)
        paste_path = paste_file.name
    buffer_name = f"{_PASTE_BUFFER}-{Path(paste_path).stem}"
    try:
        _run_tmux(socket_path, "load-buffer", "-b", buffer_name, paste_path)
        try:
            _run_tmux(
                socket_path,
                "paste-buffer",
                "-p",  # bracketed-paste markers — the TUI keeps newlines as data
                "-d",  # drop the buffer after pasting
                "-b",
                buffer_name,
                "-t",
                tmux_target,
            )
        except RuntimeError:
            with contextlib.suppress(RuntimeError):
                _run_tmux(socket_path, "delete-buffer", "-b", buffer_name)
            raise
    finally:
        with contextlib.suppress(OSError):
            os.unlink(paste_path)


def _wait_for_paste_commit(socket_path: str, tmux_target: str, content: str) -> None:
    """Wait until the paste is visibly committed before Enter.

    Submitting mid-paste folds the Enter in as a newline (rapid stdin bursts
    coalesce), leaving the message unsent. Poll for the text, then submit;
    blind-submit if no needle.
    """
    needle = _submit_needle(content)
    if needle:
        deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
        while time.monotonic() < deadline:
            if needle in _capture_pane(socket_path, tmux_target):
                break
            time.sleep(_POLL_INTERVAL_S)
    time.sleep(_PASTE_SETTLE_S)


async def inject_user_message(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    prompt_timeout_s: float | None = None,
) -> None:
    """Deliver a web-UI user message into the Goose TUI via a tmux bracketed paste.

    Waits until Goose's input prompt is on screen with no tool-approval selector
    live, clears any leftover draft, pastes *content* (multi-line safe via
    ``load-buffer``/``paste-buffer -p`` so interior newlines stay data, not
    submits), then submits with a *single* Enter. Goose submits on Enter and
    inserts a newline on Ctrl+J, so exactly one Enter is sent — a second would
    submit twice. The waits are cancellable; only the short tmux calls run in a
    worker thread.

    :param bridge_dir: The goose-native bridge dir holding ``tmux.json``.
    :param content: User text (non-empty).
    :param timeout_s: Per-readiness-gate timeout, also the limit on an
        unreadable pane.
    :param prompt_timeout_s: Bound on the whole delivery, including any hold of
        the Enter; ``None`` uses half the runner's turn idle watchdog.
    :raises GooseApprovalPendingError: If the message was not submitted because
        Goose did not reach its input prompt in time (still working, or waiting
        for a tool approval), exited, or its pane stayed unreadable, or because
        Goose started working (a selector or other output) before the Enter.
    :raises RuntimeError: If the tmux target is never advertised or a tmux
        command fails.
    """
    if not content:
        raise RuntimeError("goose-native injection requires non-empty content")
    guarded = approval_guard_enabled()
    text = _guarded_paste_text(content) if guarded else content + "\n"
    # The screen shows the message as pasted, without the control characters the paste drops.
    typed = _typed_text(text)
    if not typed:
        # Only line breaks and control characters: nothing would be left to type.
        raise RuntimeError("goose-native injection requires non-empty content")
    info = await asyncio.to_thread(_wait_for_tmux_info, bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    # Fast-fail if the TUI already exited: otherwise the readiness wait polls a dead
    # pane for the full timeout and the web message is silently lost.
    if not await asyncio.to_thread(_session_alive, socket_path, tmux_target):
        raise RuntimeError(
            "goose terminal is no longer running (the TUI exited); restart the session"
        )
    wait_s = _prompt_wait_timeout_s() if prompt_timeout_s is None else prompt_timeout_s
    # One bound for the whole delivery, so holding the Enter can't extend it.
    deadline = asyncio.get_running_loop().time() + wait_s
    idle_pane = ""
    if guarded:
        idle_pane = await _wait_for_input_prompt(
            bridge_dir, socket_path, tmux_target, deadline=deadline, unreadable_timeout_s=timeout_s
        )
    else:
        await asyncio.to_thread(_settle_pane, socket_path, tmux_target, timeout_s=timeout_s)
    # The trailing newline (unguarded) absorbs any trailing backslash so it can't escape Enter.
    payload = _paste_payload_bytes(text)
    await asyncio.to_thread(_type_message, bridge_dir, socket_path, tmux_target, payload)
    await asyncio.to_thread(_wait_for_paste_commit, socket_path, tmux_target, typed)
    if guarded:
        await _hold_enter_until_input_ready(
            bridge_dir,
            socket_path,
            tmux_target,
            idle_pane=idle_pane,
            typed=typed,
            typed_length=_typed_length(payload),
            timeout_s=timeout_s,
            deadline=deadline,
        )
        _forget_reported_status(bridge_dir)
    await asyncio.to_thread(_run_tmux, socket_path, "send-keys", "-t", tmux_target, "Enter")


def inject_interrupt(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Cancel the in-flight Goose turn by sending ``Escape`` to the pane.

    The harness ``run_turn`` returns right after the paste, so the runner's
    in-process cancel floor can't reach the turn — this is the analog of
    :func:`inject_user_message` for the web UI's Stop button.

    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    # No ``-l``: tmux must interpret ``Escape`` as a key name.
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], "Escape")
    if approval_guard_enabled():
        _record_interrupted_turn(bridge_dir)


def kill_session(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Hard-stop the Goose session by killing its tmux session.

    Terminates ``goose`` and the pane outright — the analog of the user manually
    exiting the attached TUI, for the web UI's "Stop session" affordance.

    :raises RuntimeError: If the tmux target is not advertised or kill-session fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "kill-session", "-t", info["tmux_target"])


def capture_goose_pane(bridge_dir: Path) -> str | None:
    """Return the visible Goose pane text, or ``None`` if the TUI is not running.

    Used by the runner-side approval mirror
    (:mod:`omnigent.harnesses.goose_native.permissions`) to detect Goose's in-terminal
    ``cliclack`` tool-approval prompt. ``None`` (no advertised tmux target, or a
    dead pane) is distinct from ``""`` (a live but empty capture).

    :param bridge_dir: The goose-native bridge dir holding ``tmux.json``.
    :returns: The captured pane text, or ``None`` when no live pane exists.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        return None
    socket_path, tmux_target = info["socket_path"], info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        return None
    return _capture_pane(socket_path, tmux_target)


def send_goose_pane_keys(bridge_dir: Path, *keys: str) -> None:
    """Send one or more keys to the Goose pane (tmux ``send-keys``).

    Used by the approval mirror to drive Goose's ``cliclack`` select from a web
    verdict, e.g. ``"Enter"`` to choose the highlighted "Allow" or ``"Down"`` to
    move to "Deny". Each key is a tmux key name/argument (not bracketed-paste
    data), so multi-byte keys like ``"Enter"`` / ``"Down"`` are interpreted.

    :param bridge_dir: The goose-native bridge dir holding ``tmux.json``.
    :param keys: tmux key arguments, e.g. ``"Down"`` or ``"Enter"``.
    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        raise RuntimeError("goose-native tmux target not advertised")
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], *keys)


#: Provider ``input_ready_probe``: Goose renders no idle marker, so apply the
#: same pane-settled gate as :func:`_settle_pane` to the watcher's captures.
native_input_ready = PaneSettledProbe(_SETTLE_STABLE_POLLS)
