"""TUI→web forwarder for the qwen-native harness.

The ``omnigent qwen`` wrapper launches the real ``qwen`` TUI in a runner-owned
tmux pane with ``--json-file`` pointed at the bridge dir, and
:mod:`omnigent.harnesses.qwen_native.bridge` appends web-UI messages to its ``--input-file``.
That covers the web→TUI direction, but the *embedded terminal* is then the only
surface that reflects the agent's work — the Omnigent conversation view stays
empty because nothing mirrors the transcript back into the session.

This module is that missing mirror — the qwen analog of
:mod:`omnigent.harnesses.goose_native.forwarder`. Where goose has to scrape a SQLite store,
qwen emits a structured **stream-json event stream** (verified Anthropic-shaped
against ``qwen`` v0.18.1 and v0.21.14): we tail the ``--json-file`` NDJSON by byte offset and
POST each new ``user`` / ``assistant`` message as an ``external_conversation_item``
event (which also seeds the session title).

Event shapes consumed (others are ignored defensively):

- ``{"type":"user","message":{"role":"user","content":[{"type":"text","text":...}]}}``
- ``{"type":"assistant","message":{"role":"assistant","content":[{"type":"text"|
  "thinking"|"tool_use",...}]}}`` — only ``text`` blocks are mirrored.
- ``{"type":"control_request","request":{"subtype":"can_use_tool",...},
  "request_id":...}`` and the matching ``control_response`` — the permission
  control plane. NOT handled here: the tool-approval mirror
  (:mod:`omnigent.harnesses.qwen_native.permissions`) tails the same stream and surfaces
  these as web elicitation cards. This forwarder ignores them (they carry no
  transcript prose to mirror).

Qwen v0.18 emits a terminating top-level ``result`` record. Qwen v0.21.14 no
longer emits that record; it ends each model invocation with a nested
``stream_event.message_stop``. For v0.21, a ``message_stop`` is terminal only
when the preceding assistant message is not a ``tool_use`` stop — tool-use
cycles continue with tool-result events and another model invocation. The
forwarder posts ``external_session_status`` from either real turn boundary with
the last assistant text, while the runner's PTY watcher remains a read-only UI
signal.

This module also hosts the **compaction mirror** (:func:`supervise_qwen_compaction_mirror`).
qwen compaction (its *compression*) is invisible on the ``--json-file`` stream
(``session_start``'s ``supported_events`` omits it — verified live, ``qwen``
v0.18.2), but qwen writes a ``{"type":"system","subtype":"chat_compression",
"systemPayload":{"info":{originalTokenCount,newTokenCount,compressionStatus}}}``
record to its on-disk chat recording the instant compression finishes. The mirror
tails that recording and POSTs ``external_compaction_status`` (``completed`` on
success, ``failed`` otherwise) — the completion half of the web ``/compact`` →
qwen ``/compress`` flow whose ``in_progress`` edge the runner raises on injection.
It fires for both explicit ``/compress`` and auto-compaction.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from omnigent.harnesses.qwen_native.bridge import (
    clear_turn_interrupted,
    events_file_path,
    take_turn_interrupted,
)
from omnigent.inner.native_attachments import ATTACHMENT_MARKER_STRIP_PATTERN
from omnigent.native._native_post_delivery import post_external_session_status

_logger = logging.getLogger(__name__)

#: Seconds between event-file polls. qwen flushes events per streaming step, so a
#: sub-second cadence keeps the mirrored chat tracking the terminal step by step.
_DEFAULT_POLL_INTERVAL_S = 0.4
_POST_TIMEOUT_S = 30.0

# Supervisor backoff (mirrors goose_native_forwarder.supervise_goose_forwarder).
_SUPERVISOR_INITIAL_BACKOFF_S = 1.0
_SUPERVISOR_MAX_BACKOFF_S = 30.0
_SUPERVISOR_HEALTHY_UPTIME_S = 60.0

_STATE_FILE = "qwen_forwarder.json"

# Background shells (Qwen Code v0.16+ start markers, v0.18+ finish notifications).
#: Shells tracked by id; starts past this are counted without an id.
_MAX_RUNNING_SHELLS = 32
#: Bound on shells counted without an id, so a runaway session can't grow the state.
_MAX_UNTRACKED_SHELLS = 1000
#: Recent tool_use id → name pairs kept to tell a shell start from other tools.
_MAX_TOOL_USE_NAMES = 64
_SHELL_TOOL_NAME = "run_shell_command"
#: e.g. ``Background shell bg_1a2b3c4d started (pid 123).``
_BACKGROUND_START_RE = re.compile(r"^(?:Background shell|Promoted to background:)\s+(bg_[\w-]+)")
_TASK_NOTIFICATION_RE = re.compile(r"<task-notification>(.*?)</task-notification>", re.DOTALL)
_TASK_ID_RE = re.compile(r"<task-id>\s*(bg_[\w-]+)\s*</task-id>")
_TASK_KIND_RE = re.compile(r"<kind>\s*(\w+)\s*</kind>")
_TASK_STATUS_RE = re.compile(r"<status>\s*(\w+)\s*</status>")
_FINISHED_SHELL_STATUSES = frozenset({"completed", "failed", "cancelled"})

# Dedup window: the number of most-recently-posted event uuids persisted so a
# truncation/relaunch re-read (offset rewinds to 0) doesn't re-post them. The
# window must keep the *most recent* uuids, so ``seen`` is an insertion-ordered
# mapping (a ``dict`` used as an ordered set), not a ``set`` — ``list(set)`` is
# hash-ordered, which would make the ``[-_DEDUP_WINDOW:]`` cap keep an arbitrary
# subset and re-post recent history on a long-session relaunch.
_DEDUP_WINDOW = 512

#: Qwen writes an unrecovered provider error as assistant text with this prefix
#: then ends the turn with a normal ``message_stop`` (the TUI ``--json-file``
#: path has no error ``result``). Matches Qwen Code's ``API_ERROR_PREFIX``.
_QWEN_API_ERROR_PREFIX = "[API Error: "


def _new_seen(uuids: Iterable[str] | None = None) -> dict[str, None]:
    """Build the insertion-ordered dedup set (``dict`` used as an ordered set)."""
    return dict.fromkeys(uuids or [])


# The executor injects ``[Attached: <path>]`` (or the could-not-load marker
# from native_attachments) for web-UI attachments before submitting; strip them
# from the mirrored bubble (internal bridge details).
_ATTACHMENT_MARKER_RE = re.compile(ATTACHMENT_MARKER_STRIP_PATTERN)


@dataclass
class _BackgroundShells:
    """Qwen background shells started and not yet reported finished.

    :param running_ids: ``bg_…`` ids still running, in start order (capped).
    :param tool_use_names: Recent ``tool_use`` id → tool name, to tell shell starts apart.
    :param untracked: Shells started past the id cap and not yet seen finishing. A
        finish for an id not in ``running_ids`` retires one of them, so the count never
        reads zero while one of those shells might still run.
    """

    running_ids: list[str] = field(default_factory=list)
    tool_use_names: dict[str, str] = field(default_factory=dict)
    untracked: int = 0

    def count(self) -> int:
        """Return how many background shells may still be running."""
        return len(self.running_ids) + self.untracked

    def copy(self) -> _BackgroundShells:
        """Return an independent copy, so an undelivered read never mutates committed state."""
        return _BackgroundShells(list(self.running_ids), dict(self.tool_use_names), self.untracked)

    def clear(self) -> None:
        """Forget every shell, e.g. when the event file was truncated."""
        self.running_ids.clear()
        self.tool_use_names.clear()
        self.untracked = 0

    def to_json(self) -> dict[str, object]:
        """Return the JSON form persisted in the state file."""
        return {
            "running_ids": self.running_ids,
            "tool_use_names": self.tool_use_names,
            "untracked": self.untracked,
        }

    @classmethod
    def from_json(cls, value: object) -> _BackgroundShells:
        """Load a persisted tally, dropping malformed entries rather than failing."""
        if not isinstance(value, dict):
            return cls()
        ids = value.get("running_ids")
        names = value.get("tool_use_names")
        running = (
            [shell_id for shell_id in ids if isinstance(shell_id, str)]
            if isinstance(ids, list)
            else []
        )
        tools = (
            {key: name for key, name in names.items() if isinstance(name, str)}
            if isinstance(names, dict)
            else {}
        )
        untracked = value.get("untracked")
        overflow = max(len(running) - _MAX_RUNNING_SHELLS, 0)
        return cls(
            running_ids=running[:_MAX_RUNNING_SHELLS],
            tool_use_names=dict(list(tools.items())[-_MAX_TOOL_USE_NAMES:]),
            untracked=min(
                (untracked if isinstance(untracked, int) and untracked > 0 else 0) + overflow,
                _MAX_UNTRACKED_SHELLS,
            ),
        )


@dataclass
class _ForwardState:
    """Durable forwarder cursor, persisted to ``bridge_dir/qwen_forwarder.json``.

    :param offset: Byte offset into the ``--json-file`` already consumed. The
        event file is append-only within a TUI lifetime; a relaunched terminal
        truncates it (see :func:`~omnigent.harnesses.qwen_native.bridge.prepare_bridge_files`),
        which we detect as ``size < offset`` and reset to 0.
    :param seen_uuids: Recently posted event uuids, for idempotent dedup across a
        truncation/restart. Bounded to the most recent entries.
    :param turn_end_interrupted: Per turn-end uuid not yet delivered, whether a Stop
        interrupted it. Decided once, so a retry can't take a later turn's Stop.
    :param background_shells: Running background-shell tally, committed with the cursor.
    :param background_reported_count: Background count last sent on an idle edge.
    """

    offset: int = 0
    seen_uuids: list[str] | None = None
    last_assistant_text: str = ""
    # ``None`` means no assistant message is awaiting its ``message_stop``;
    # ``""`` represents qwen's JSON null/missing terminal stop reason.
    last_assistant_stop_reason: str | None = None
    turn_end_interrupted: dict[str, bool] = field(default_factory=dict)
    background_shells: _BackgroundShells = field(default_factory=_BackgroundShells)
    background_reported_count: int = 0


def _read_state(bridge_dir: Path) -> _ForwardState:
    """Load the persisted forward cursor, or a cold default."""
    try:
        raw = (bridge_dir / _STATE_FILE).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return _ForwardState(offset=0, seen_uuids=[])
    if not isinstance(data, dict):
        return _ForwardState(offset=0, seen_uuids=[])
    offset = data.get("offset")
    seen = data.get("seen_uuids")
    interrupted = data.get("turn_end_interrupted")
    reported = data.get("background_reported_count")
    return _ForwardState(
        offset=offset if isinstance(offset, int) and offset >= 0 else 0,
        seen_uuids=[u for u in seen if isinstance(u, str)] if isinstance(seen, list) else [],
        last_assistant_text=(
            data.get("last_assistant_text")
            if isinstance(data.get("last_assistant_text"), str)
            else ""
        ),
        last_assistant_stop_reason=(
            data.get("last_assistant_stop_reason")
            if isinstance(data.get("last_assistant_stop_reason"), str)
            else None
        ),
        turn_end_interrupted=(
            {
                uuid: flag
                for uuid, flag in interrupted.items()
                if isinstance(uuid, str) and isinstance(flag, bool)
            }
            if isinstance(interrupted, dict)
            else {}
        ),
        background_shells=_BackgroundShells.from_json(data.get("background_shells")),
        background_reported_count=(reported if isinstance(reported, int) and reported >= 0 else 0),
    )


def _write_state(bridge_dir: Path, state: _ForwardState) -> bool:
    """Atomically persist the forward cursor (tmp write + rename)."""
    try:
        bridge_dir.mkdir(parents=True, exist_ok=True)
        tmp = bridge_dir / (_STATE_FILE + ".tmp")
        # Cap the dedup window so the state file can't grow unbounded. The list
        # is insertion-ordered (see _new_seen), so this keeps the most recent
        # _DEDUP_WINDOW uuids — the ones a relaunch re-read is most likely to hit.
        seen = (state.seen_uuids or [])[-_DEDUP_WINDOW:]
        tmp.write_text(
            json.dumps(
                {
                    "offset": state.offset,
                    "seen_uuids": seen,
                    "last_assistant_text": state.last_assistant_text,
                    "last_assistant_stop_reason": state.last_assistant_stop_reason,
                    "turn_end_interrupted": state.turn_end_interrupted,
                    "background_shells": state.background_shells.to_json(),
                    "background_reported_count": state.background_reported_count,
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp, bridge_dir / _STATE_FILE)
        return True
    except OSError:
        _logger.warning("qwen forwarder could not persist state to %s", bridge_dir, exc_info=True)
        return False


def clear_qwen_bridge_state(bridge_dir: Path) -> None:
    """Remove the persisted forward cursor so a re-created terminal starts clean.

    A background count the server still shows survives the reset as an owed zero, so
    the new terminal's first idle edge clears it rather than omitting the field.
    """
    owed = _read_state(bridge_dir).background_reported_count
    if owed > 0:
        # Replaced atomically, so no crash window can lose the owed zero.
        _write_state(
            bridge_dir, _ForwardState(offset=0, seen_uuids=[], background_reported_count=owed)
        )
    else:
        with contextlib.suppress(OSError):
            (bridge_dir / _STATE_FILE).unlink()
    clear_turn_interrupted(bridge_dir)


@dataclass
class _MirrorItem:
    """One conversation item ready to POST, plus the event uuid that produced it."""

    uuid: str
    item_type: str
    item_data: dict[str, object]
    response_id: str


@dataclass
class _TerminalStatus:
    """One authoritative qwen turn-completion record.

    :param offset: Byte offset in the events file where this record starts.
    :param running_background_count: Background shells running when this record was read.
    """

    uuid: str
    status: str
    output: str | None
    response_id: str
    offset: int = 0
    running_background_count: int = 0


def _text_from_content(content: object) -> str:
    """Join the ``text`` blocks of a stream-json message ``content`` array.

    ``thinking`` and ``tool_use`` blocks are skipped — only user-facing prose is
    mirrored into the chat bubble. Tolerant of a bare string or odd shapes so a
    schema tweak degrades to "best available text" rather than dropping the row.
    """
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts).strip()


def _event_to_item(event: dict[str, object], agent_name: str) -> _MirrorItem | None:
    """Convert one qwen stream-json event to a mirror item, or ``None`` to skip it."""
    etype = event.get("type")
    if etype not in ("user", "assistant"):
        # control_request / control_response (the permission control plane) carry
        # no transcript prose; the tool-approval mirror
        # (omnigent.harnesses.qwen_native.permissions) owns them off the same stream.
        return None
    uuid = event.get("uuid")
    if not isinstance(uuid, str) or not uuid:
        return None
    message = event.get("message")
    if not isinstance(message, dict):
        return None
    text = _ATTACHMENT_MARKER_RE.sub("", _text_from_content(message.get("content"))).strip()
    if not text:
        return None  # tool-only / thinking-only turn with no prose
    response_id = f"qwen:{uuid}"
    if etype == "user":
        return _MirrorItem(
            uuid=uuid,
            item_type="message",
            item_data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            response_id=response_id,
        )
    return _MirrorItem(
        uuid=uuid,
        item_type="message",
        item_data={
            "role": "assistant",
            "agent": agent_name,
            "content": [{"type": "output_text", "text": text}],
        },
        response_id=response_id,
    )


def _assistant_stop_reason(event: dict[str, object]) -> str | None:
    """Return the stop reason from a top-level assistant event.

    ``None`` means *not an assistant event*. Qwen serializes a successful final
    answer with a JSON null (and older fixtures omit the key), represented here
    as ``""`` so it remains distinguishable from no assistant context.
    """
    if event.get("type") != "assistant":
        return None
    message = event.get("message")
    if not isinstance(message, dict):
        return None
    stop_reason = message.get("stop_reason")
    return stop_reason if isinstance(stop_reason, str) else ""


def _event_to_terminal(
    event: dict[str, object],
    last_assistant_text: str,
    last_assistant_stop_reason: str | None = None,
) -> _TerminalStatus | None:
    """Convert qwen's version-specific terminating record to session status."""
    event_type = event.get("type")
    if event_type == "result":
        # Qwen's result builder permits caller-defined success subtypes;
        # is_error is the protocol's authoritative discriminator.
        failed = event.get("is_error") is True
        result = event.get("result")
        result_text = result.strip() if isinstance(result, str) else ""
        output = result_text or last_assistant_text or None
    elif event_type == "stream_event":
        stream_event = event.get("event")
        if (
            not isinstance(stream_event, dict)
            or stream_event.get("type") != "message_stop"
            or last_assistant_stop_reason is None
            or last_assistant_stop_reason == "tool_use"
        ):
            return None
        output = last_assistant_text or None
        # message_stop carries no error channel. A turn that ends on Qwen's
        # ``[API Error: ...]`` text has failed even though the stream looks
        # clean; other dying turns are surfaced by the runner's terminal-exit
        # watcher, not this edge.
        failed = output is not None and output.startswith(_QWEN_API_ERROR_PREFIX)
    else:
        return None
    uuid = event.get("uuid")
    if not isinstance(uuid, str) or not uuid:
        return None
    return _TerminalStatus(
        uuid=uuid,
        status="failed" if failed else "idle",
        output=output,
        response_id=f"qwen:{uuid}",
    )


def _remember_tool_use(shells: _BackgroundShells, block: dict[str, object]) -> None:
    """Record a ``tool_use`` id → name pair, evicting the oldest past the cap."""
    tool_id = block.get("id")
    name = block.get("name")
    if not (isinstance(tool_id, str) and isinstance(name, str)):
        return
    shells.tool_use_names[tool_id] = name
    while len(shells.tool_use_names) > _MAX_TOOL_USE_NAMES:
        del shells.tool_use_names[next(iter(shells.tool_use_names))]


def _count_background_start(shells: _BackgroundShells, block: dict[str, object]) -> None:
    """Track a ``run_shell_command`` tool_result that Qwen says started a background shell."""
    tool_use_id = block.get("tool_use_id")
    content = block.get("content")
    if not (isinstance(tool_use_id, str) and isinstance(content, str)) or "bg_" not in content:
        return
    if shells.tool_use_names.get(tool_use_id) != _SHELL_TOOL_NAME:
        return
    match = _BACKGROUND_START_RE.match(content)
    if match is None:
        return
    shell_id = match.group(1)
    if shell_id in shells.running_ids:
        return
    if len(shells.running_ids) < _MAX_RUNNING_SHELLS:
        shells.running_ids.append(shell_id)
    else:
        shells.untracked = min(shells.untracked + 1, _MAX_UNTRACKED_SHELLS)


def _finish_background_shells(shells: _BackgroundShells, text: str) -> None:
    """Stop tracking each shell that a ``<task-notification>`` in *text* reports finished.

    Qwen joins queued notifications with blank lines, so every block is read. A typed
    user message that starts with the tag is indistinguishable from an injected one.
    """
    if "bg_" not in text or not text.lstrip().startswith("<task-notification>"):
        return
    for body in _TASK_NOTIFICATION_RE.findall(text):
        task_id = _TASK_ID_RE.search(body)
        kind = _TASK_KIND_RE.search(body)
        status = _TASK_STATUS_RE.search(body)
        if task_id is None or kind is None or status is None:
            continue
        if kind.group(1) != "shell" or status.group(1) not in _FINISHED_SHELL_STATUSES:
            continue
        if task_id.group(1) in shells.running_ids:
            shells.running_ids.remove(task_id.group(1))
        elif shells.untracked > 0:
            shells.untracked -= 1


def _track_background_shells(event: dict[str, object], shells: _BackgroundShells) -> None:
    """Update the background-shell tally from one decoded event. Fails open on odd shapes."""
    event_type = event.get("type")
    if event_type not in ("user", "assistant"):
        return
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if event_type == "assistant" and block_type == "tool_use":
            _remember_tool_use(shells, block)
        elif event_type == "user" and block_type == "tool_result":
            _count_background_start(shells, block)
        elif event_type == "user" and block_type == "text":
            text = block.get("text")
            if isinstance(text, str):
                _finish_background_shells(shells, text)


def _read_new_forward_events(
    events_file: Path,
    offset: int,
    seen: Collection[str],
    agent_name: str,
    last_assistant_text: str,
    last_assistant_stop_reason: str | None = None,
    *,
    background_shells: _BackgroundShells | None = None,
) -> tuple[list[_MirrorItem | _TerminalStatus], int, str, str | None]:
    """Read mirror items and terminal records in wire order past *offset*.

    *background_shells* is updated in place, so pass a copy to leave committed state
    untouched until the actions are delivered.
    """
    shells = background_shells if background_shells is not None else _BackgroundShells()
    try:
        size = events_file.stat().st_size
    except OSError:
        return [], offset, last_assistant_text, last_assistant_stop_reason
    if size < offset:
        offset = 0
        last_assistant_text = ""
        last_assistant_stop_reason = None
        shells.clear()
    if size == offset:
        return [], offset, last_assistant_text, last_assistant_stop_reason
    try:
        with open(events_file, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size - offset)
    except OSError:
        return [], offset, last_assistant_text, last_assistant_stop_reason
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], offset, last_assistant_text, last_assistant_stop_reason
    consumed = data[: last_nl + 1]
    new_offset = offset + len(consumed)
    actions: list[_MirrorItem | _TerminalStatus] = []
    encountered = set(seen)
    line_start = offset
    for line in consumed.split(b"\n"):
        record_offset = line_start
        line_start += len(line) + 1
        raw = line.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "user":
            last_assistant_stop_reason = None
        assistant_stop_reason = _assistant_stop_reason(event)
        if assistant_stop_reason is not None:
            last_assistant_stop_reason = assistant_stop_reason
        _track_background_shells(event, shells)
        item = _event_to_item(event, agent_name)
        if item is not None:
            # A record already delivered (a retry re-reading the batch) still sets the
            # turn's answer; only its POST is skipped.
            if item.uuid not in encountered:
                actions.append(item)
                encountered.add(item.uuid)
            last_assistant_text = _assistant_text_after_action(last_assistant_text, item)
            continue
        if item is None and assistant_stop_reason is not None:
            # A thinking-only or tool-only message has no prose, so this turn's output is
            # empty; it must not restate an earlier line.
            last_assistant_text = ""
        terminal = _event_to_terminal(event, last_assistant_text, last_assistant_stop_reason)
        if terminal is not None:
            if terminal.uuid not in encountered:
                terminal.offset = record_offset
                terminal.running_background_count = shells.count()
                actions.append(terminal)
                encountered.add(terminal.uuid)
            # A turn end closes its turn whether or not this read delivers it.
            last_assistant_text = ""
            last_assistant_stop_reason = None
    return actions, new_offset, last_assistant_text, last_assistant_stop_reason


def _assistant_text_after_action(current: str, action: _MirrorItem | _TerminalStatus) -> str:
    """Return the assistant buffer after one successfully delivered action."""
    if isinstance(action, _TerminalStatus):
        return ""
    role = action.item_data.get("role")
    if role == "user":
        return ""
    if role != "assistant":
        return current
    content = action.item_data.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        return current
    text = content[0].get("text")
    return text if isinstance(text, str) else current


async def _post_conversation_item(
    client: httpx.AsyncClient, *, session_id: str, item: _MirrorItem
) -> None:
    """POST one mirrored item as an ``external_conversation_item`` event."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": item.item_type,
                "item_data": item.item_data,
                "response_id": item.response_id,
                # The event uuid is stable across a re-read of the events file.
                "source_id": f"qwen:{item.uuid}",
            },
        },
    )
    resp.raise_for_status()


async def _post_external_session_status(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    terminal: _TerminalStatus,
    interrupted: bool = False,
    background_task_count: int | None = None,
) -> None:
    """POST one authoritative qwen terminal edge through the shared native helper.

    A turn-end record is a confirmed completion: its idle edge sends its own output
    (``""`` for a thinking-only turn) so the server doesn't backfill an earlier line.
    An interrupted turn stays unconfirmed, and failed edges never carry ``turn_completed``.
    """
    confirmed = terminal.status == "idle" and not interrupted
    await post_external_session_status(
        client,
        session_id=session_id,
        status=terminal.status,
        output=(terminal.output or "") if confirmed else terminal.output,
        response_id=terminal.response_id,
        background_task_count=background_task_count,
        turn_completed=True if confirmed else None,
    )


def _background_count_to_report(running: int, last_reported: int) -> int | None:
    """Return the background count an idle edge should carry, or ``None`` to omit it.

    Sent while shells run, and once as ``0`` when the last sent count was above zero.
    A session that never ran a shell never adds the field.
    """
    if running > 0 or last_reported > 0:
        return running
    return None


def _turn_end_was_interrupted(
    bridge_dir: Path, state: _ForwardState, terminal: _TerminalStatus
) -> bool:
    """Decide once whether a Stop interrupted this turn end; retries reuse that decision."""
    if terminal.uuid not in state.turn_end_interrupted:
        state.turn_end_interrupted[terminal.uuid] = take_turn_interrupted(
            bridge_dir, record_offset=terminal.offset
        )
        _write_state(bridge_dir, state)
    return state.turn_end_interrupted[terminal.uuid]


async def _deliver_forward_actions(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    state: _ForwardState,
    actions: list[_MirrorItem | _TerminalStatus],
) -> None:
    """Deliver actions in order and durably commit each successful POST."""
    seen = _new_seen(state.seen_uuids)
    for action in actions:
        if isinstance(action, _MirrorItem):
            await _post_conversation_item(client, session_id=session_id, item=action)
        else:
            interrupted = _turn_end_was_interrupted(bridge_dir, state, action)
            background_count = (
                _background_count_to_report(
                    action.running_background_count, state.background_reported_count
                )
                if action.status == "idle"
                else None
            )
            await _post_external_session_status(
                client,
                session_id=session_id,
                terminal=action,
                interrupted=interrupted,
                background_task_count=background_count,
            )
            if background_count is not None:
                state.background_reported_count = background_count
            state.turn_end_interrupted.pop(action.uuid, None)
        seen[action.uuid] = None
        state.seen_uuids = list(seen)
        state.last_assistant_text = _assistant_text_after_action(state.last_assistant_text, action)
        # Keep the prior offset until every action from this read is delivered.
        # On a later POST failure, retry re-reads the batch but skips each
        # already-delivered uuid while retaining the assistant output.
        _write_state(bridge_dir, state)


async def forward_qwen_events_to_session(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    events_file: Path | None = None,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Tail qwen's ``--json-file`` and mirror new messages into the AP session.

    Polls the event file past a persisted byte offset, posting each new
    user/assistant message as an ``external_conversation_item``. The offset +
    dedup set are persisted to ``bridge_dir`` so a supervisor restart resumes
    without re-posting.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP headers (auth normally via ``auth``).
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: The qwen-native bridge dir (holds the persisted cursor).
    :param agent_name: Agent label stamped on mirrored assistant items.
    :param events_file: qwen ``--json-file`` path; defaults to the bridge dir's.
    :param poll_interval_s: Seconds between event-file polls.
    :param auth: Optional refresh-capable httpx Auth for remote deployments.
    :returns: Never normally returns; cancel the task to stop it.
    """
    target = events_file or events_file_path(bridge_dir)
    state = _read_state(bridge_dir)
    timeout = httpx.Timeout(_POST_TIMEOUT_S)
    from omnigent.cli_auth import open_server_client

    async with open_server_client(base_url, headers=headers, auth=auth, timeout=timeout) as client:
        while True:
            try:
                await _forward_new_events(
                    client,
                    session_id=session_id,
                    bridge_dir=bridge_dir,
                    events_file=target,
                    agent_name=agent_name,
                    state=state,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception(
                    "qwen forwarder poll failed; session=%s bridge_dir=%s",
                    session_id,
                    bridge_dir,
                )
            await asyncio.sleep(poll_interval_s)


async def _forward_new_events(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    events_file: Path,
    agent_name: str,
    state: _ForwardState,
) -> None:
    """Read events past the cursor, deliver them, then commit the cursor.

    The background-shell tally is read into a copy and committed with the cursor, so a
    failed delivery re-reads the same batch from the same committed state.
    """
    pending_shells = state.background_shells.copy()
    (
        actions,
        new_offset,
        next_assistant_text,
        next_assistant_stop_reason,
    ) = await asyncio.to_thread(
        _read_new_forward_events,
        events_file,
        state.offset,
        _new_seen(state.seen_uuids),
        agent_name,
        state.last_assistant_text,
        state.last_assistant_stop_reason,
        background_shells=pending_shells,
    )
    await _deliver_forward_actions(
        client,
        session_id=session_id,
        bridge_dir=bridge_dir,
        state=state,
        actions=actions,
    )
    if new_offset != state.offset or actions:
        state.offset = new_offset
        state.last_assistant_text = next_assistant_text
        state.last_assistant_stop_reason = next_assistant_stop_reason
        state.background_shells = pending_shells
        _write_state(bridge_dir, state)


def _supervisor_monotonic() -> float:
    """Indirection so tests can stub the supervisor's clock."""
    return time.monotonic()


async def _supervisor_sleep(seconds: float) -> None:
    """Indirection so tests can stub the supervisor's backoff sleep."""
    await asyncio.sleep(seconds)


async def supervise_qwen_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    events_file: Path | None = None,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Run :func:`forward_qwen_events_to_session` under a restart supervisor.

    Mirrors :func:`omnigent.harnesses.goose_native.forwarder.supervise_goose_forwarder`:
    bounded exponential backoff, :class:`asyncio.CancelledError` propagates for
    clean teardown, and the persisted offset means restarts resume exactly where
    they left off.

    :returns: Never normally returns; cancel the task to stop it.
    """
    backoff_s = _SUPERVISOR_INITIAL_BACKOFF_S
    while True:
        run_started_at = _supervisor_monotonic()
        crash_exc: Exception | None = None
        try:
            await forward_qwen_events_to_session(
                base_url=base_url,
                headers=headers,
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name=agent_name,
                events_file=events_file,
                poll_interval_s=poll_interval_s,
                auth=auth,
            )
            _logger.warning(
                "qwen forwarder returned unexpectedly; restarting; session=%s bridge_dir=%s",
                session_id,
                bridge_dir,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — supervisor restarts on any Exception
            crash_exc = exc
        if _supervisor_monotonic() - run_started_at >= _SUPERVISOR_HEALTHY_UPTIME_S:
            backoff_s = _SUPERVISOR_INITIAL_BACKOFF_S
        if crash_exc is not None:
            _logger.error(
                "qwen forwarder crashed; restarting in %.1fs; session=%s bridge_dir=%s",
                backoff_s,
                session_id,
                bridge_dir,
                exc_info=crash_exc,
            )
        await _supervisor_sleep(backoff_s)
        backoff_s = min(backoff_s * 2.0, _SUPERVISOR_MAX_BACKOFF_S)


# --- Compaction mirror (chat-recording tail → external_compaction_status) ------

#: qwen's CompressionStatus enum (verified, qwen v0.18.2): 1 = COMPRESSED (success),
#: 2/3 = COMPRESSION_FAILED_*. 1 → completed; anything else → failed.
_COMPRESSION_STATUS_OK = 1


def _compaction_status_from_record(record: dict[str, object]) -> str | None:
    """Map a chat-recording line to a compaction status, or ``None`` to skip it.

    Returns ``"completed"`` for a successful ``chat_compression`` record,
    ``"failed"`` for a failed one, and ``None`` for any other line.
    """
    if record.get("type") != "system" or record.get("subtype") != "chat_compression":
        return None
    payload = record.get("systemPayload")
    info = payload.get("info") if isinstance(payload, dict) else None
    status = info.get("compressionStatus") if isinstance(info, dict) else None
    return "completed" if status == _COMPRESSION_STATUS_OK else "failed"


def _read_new_compaction_statuses(recording: Path, offset: int) -> tuple[list[str], int]:
    """Read NDJSON lines past *offset*, returning new compaction statuses + offset.

    Same tail discipline as :func:`_read_new_forward_events` (truncation rewind, only
    newline-terminated lines consumed), but scoped to ``chat_compression`` records.
    """
    try:
        size = recording.stat().st_size
    except OSError:
        return [], offset  # recording not created yet — retry next poll
    if size < offset:
        offset = 0  # truncated/recreated
    if size == offset:
        return [], offset
    try:
        with open(recording, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size - offset)
    except OSError:
        return [], offset
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], offset
    consumed = data[: last_nl + 1]
    new_offset = offset + len(consumed)
    statuses: list[str] = []
    for raw in consumed.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        status = _compaction_status_from_record(record)
        if status is not None:
            statuses.append(status)
    return statuses, new_offset


async def _post_external_compaction_status(
    client: httpx.AsyncClient, *, session_id: str, status: str
) -> None:
    """POST one ``external_compaction_status`` event; the server republishes the SSE."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_compaction_status", "data": {"status": status}},
    )
    resp.raise_for_status()


async def supervise_qwen_compaction_mirror(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    recording_path: Path,
    auth: httpx.Auth | None = None,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
) -> None:
    """Tail qwen's chat recording and mirror compaction completions to the session.

    Seeds the read offset at the recording's current end of file so only
    compactions that happen *after* launch are posted — a resumed session's
    recording already holds prior ``chat_compression`` records, and re-posting them
    would flash stale "Conversation compacted" dividers. Self-healing: any error is
    logged and the loop continues (a transient blip never abandons the mirror);
    cancellation propagates for clean teardown. Best-effort, like the approval
    mirror — the offset is in-memory, so a forwarder restart may miss a compaction
    that lands during the gap, which only drops one divider.

    :param recording_path: qwen's chat recording for this session (see
        :func:`omnigent.harnesses.qwen_native.bridge.qwen_session_recording_path`).
    """
    try:
        offset = recording_path.stat().st_size
    except OSError:
        offset = 0  # not created yet; first poll reads from the start
    timeout = httpx.Timeout(_POST_TIMEOUT_S)
    from omnigent.cli_auth import open_server_client

    async with open_server_client(base_url, headers=headers, auth=auth, timeout=timeout) as client:
        while True:
            try:
                statuses, offset = await asyncio.to_thread(
                    _read_new_compaction_statuses, recording_path, offset
                )
                for status in statuses:
                    await _post_external_compaction_status(
                        client, session_id=session_id, status=status
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception(
                    "qwen compaction mirror poll failed; session=%s recording=%s",
                    session_id,
                    recording_path,
                )
            await asyncio.sleep(poll_interval_s)
