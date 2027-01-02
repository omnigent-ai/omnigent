"""TUI→web forwarder for the copilot-native harness.

The ``omnigent copilot`` wrapper launches the real ``copilot`` TUI in a
runner-owned tmux pane, and :mod:`omnigent.harnesses.copilot_native.bridge`
injects web-UI messages via tmux paste. The *embedded terminal* is then the
only surface that reflects the agent's work — the Omnigent conversation view
stays empty because nothing mirrors the transcript back into the session.

This module is that missing mirror — the copilot analog of
:mod:`omnigent.harnesses.qwen_native.forwarder`. Copilot persists a structured
**event log** at ``$COPILOT_HOME/session-state/<id>/events.jsonl`` (verified
against ``copilot`` v1.0.122): we tail it by byte offset and POST each new
``user.message`` / ``assistant.message`` as an ``external_conversation_item``
event (which also seeds the session title).

Event shapes consumed (others are ignored defensively):

- ``{"type":"user.message","data":{"content":...,"source":...}}`` — mirrored
  when ``content`` is non-empty and ``source`` is not ``"memory"`` (memory
  injections are framework-internal rows with empty ``content`` anyway).
- ``{"type":"assistant.message","data":{"content":...,"toolRequests":[...]}}`` —
  only ``content`` text is mirrored; tool calls come from the tool events below.
- ``{"type":"tool.execution_start","data":{"toolCallId":...,"toolName":...,"arguments":...}}``
  and ``tool.execution_complete`` (``success``, ``result.content``, ``error.message``)
  — mirrored as ``function_call`` / ``function_call_output`` items.
- ``{"type":"assistant.turn_end","data":{"turnId":...}}`` — the authoritative
  turn boundary; posts ``external_session_status`` ``idle`` with the last
  assistant text.
- ``{"type":"session.compaction_start"}`` / ``session.compaction_complete`` —
  posted as ``external_compaction_status`` ``in_progress`` / ``completed`` /
  ``failed`` (``data.success`` discriminates). Unlike qwen, compaction rides
  this same stream, so no separate recording-tail mirror is needed.
- ``{"type":"session.usage_record","data":{"usage":{"inputTokens":...,...}}}`` —
  one model call's tokens; summed into ``external_session_usage`` totals, with
  ``maxPromptTokens`` as the context window.
- ``{"type":"session.shutdown"}`` — terminal too: the TUI is exiting; post the
  final ``idle`` edge so the web session doesn't look mid-turn.
- ``{"type":"session.error","data":{"errorType":...,"message":...}}`` — a turn
  that died (quota, auth, model errors); posted as ``failed`` with the message.

Only the main agent's events lack ``agentId``; a sub-agent's messages, tools,
turn ends, errors and usage carry it and are skipped here.

Each event carries a unique ``id``; it doubles as the dedup key + response_id
namespace (``copilot:<id>``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path

import httpx

from omnigent.inner.native_attachments import ATTACHMENT_MARKER_STRIP_PATTERN
from omnigent.util.http_retry import wait_out_rate_limits

_logger = logging.getLogger(__name__)

#: Seconds between event-file polls. copilot flushes events per step, so a
#: sub-second cadence keeps the mirrored chat tracking the terminal.
_DEFAULT_POLL_INTERVAL_S = 0.4
_POST_TIMEOUT_S = 30.0

# Supervisor backoff (mirrors qwen_native_forwarder.supervise_copilot_forwarder).
_SUPERVISOR_INITIAL_BACKOFF_S = 1.0
_SUPERVISOR_MAX_BACKOFF_S = 30.0
_SUPERVISOR_HEALTHY_UPTIME_S = 60.0

_STATE_FILE = "copilot_forwarder.json"

# Dedup window: the number of most-recently-posted event ids persisted so a
# truncation/relaunch re-read (offset rewinds to 0) doesn't re-post them. Kept
# insertion-ordered (``dict`` used as an ordered set) so the cap keeps the most
# recent ids.
_DEDUP_WINDOW = 512


def _new_seen(uuids: Iterable[str] | None = None) -> dict[str, None]:
    """Build the insertion-ordered dedup set (``dict`` used as an ordered set)."""
    return dict.fromkeys(uuids or [])


# The executor injects ``[Attached: <path>]`` (or the could-not-load marker
# from native_attachments) for web-UI attachments before submitting; strip them
# from the mirrored bubble (internal bridge details).
_ATTACHMENT_MARKER_RE = re.compile(ATTACHMENT_MARKER_STRIP_PATTERN)


@dataclass
class _ForwardState:
    """Durable forwarder cursor, persisted to ``bridge_dir/copilot_forwarder.json``.

    :param offset: Byte offset into ``events.jsonl`` already consumed. The file
        is append-only across launches (unlike qwen's per-launch bridge file),
        so the cursor survives resume; ``size < offset`` still resets to 0 as a
        defensive truncation check.
    :param seen_uuids: Recently posted event ids, for idempotent dedup across a
        truncation/restart. Bounded to the most recent entries.
    :param last_assistant_text: Most recent mirrored assistant text, used as the
        ``output`` on the turn-end status edge.
    :param input_tokens: Session input tokens posted so far, cache reads included.
    :param output_tokens: Session output tokens posted so far.
    :param cache_read_tokens: Session cache-read tokens posted so far.
    """

    offset: int = 0
    seen_uuids: list[str] | None = None
    last_assistant_text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0


def _read_state(bridge_dir: Path) -> _ForwardState:
    """Load the persisted forward cursor, or a cold default."""
    try:
        raw = (bridge_dir / _STATE_FILE).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return _ForwardState(offset=0, seen_uuids=[])
    offset = data.get("offset")
    seen = data.get("seen_uuids")
    return _ForwardState(
        offset=offset if isinstance(offset, int) and offset >= 0 else 0,
        seen_uuids=[u for u in seen if isinstance(u, str)] if isinstance(seen, list) else [],
        last_assistant_text=(
            data.get("last_assistant_text")
            if isinstance(data.get("last_assistant_text"), str)
            else ""
        ),
        input_tokens=_non_negative_int(data.get("input_tokens")),
        output_tokens=_non_negative_int(data.get("output_tokens")),
        cache_read_tokens=_non_negative_int(data.get("cache_read_tokens")),
    )


def _non_negative_int(value: object) -> int:
    """Return *value* as a token count, or 0 when it isn't one."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _write_state(bridge_dir: Path, state: _ForwardState) -> bool:
    """Atomically persist the forward cursor (tmp write + rename)."""
    try:
        bridge_dir.mkdir(parents=True, exist_ok=True)
        tmp = bridge_dir / (_STATE_FILE + ".tmp")
        seen = (state.seen_uuids or [])[-_DEDUP_WINDOW:]
        tmp.write_text(
            json.dumps(
                {
                    "offset": state.offset,
                    "seen_uuids": seen,
                    "last_assistant_text": state.last_assistant_text,
                    "input_tokens": state.input_tokens,
                    "output_tokens": state.output_tokens,
                    "cache_read_tokens": state.cache_read_tokens,
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp, bridge_dir / _STATE_FILE)
        return True
    except OSError:
        _logger.warning(
            "copilot forwarder could not persist state to %s", bridge_dir, exc_info=True
        )
        return False


def clear_copilot_bridge_state(bridge_dir: Path) -> None:
    """Remove the persisted forward cursor so a re-created terminal starts clean."""
    with contextlib.suppress(OSError):
        (bridge_dir / _STATE_FILE).unlink()


@dataclass
class _MirrorItem:
    """One conversation item ready to POST, plus the event id that produced it."""

    uuid: str
    item_type: str
    item_data: dict[str, object]
    response_id: str


@dataclass
class _TerminalStatus:
    """One authoritative copilot turn-completion record."""

    uuid: str
    status: str
    output: str | None
    response_id: str


@dataclass
class _CompactionStatus:
    """One compaction edge to POST (``in_progress`` / ``completed`` / ``failed``)."""

    uuid: str
    status: str


def _tool_event_to_item(
    etype: str, uuid: str, data: dict[str, object], agent_name: str
) -> _MirrorItem | None:
    """Convert a ``tool.execution_*`` record to a function call or its output."""
    call_id = data.get("toolCallId")
    if not isinstance(call_id, str) or not call_id:
        return None
    response_id = f"copilot:{uuid}"
    if etype == "tool.execution_start":
        name = data.get("toolName")
        if not isinstance(name, str) or not name:
            return None
        arguments = data.get("arguments")
        return _MirrorItem(
            uuid=uuid,
            item_type="function_call",
            item_data={
                "agent": agent_name,
                "name": name,
                "arguments": json.dumps(
                    {} if arguments is None else arguments, ensure_ascii=False
                ),
                "call_id": call_id,
            },
            response_id=response_id,
        )
    return _MirrorItem(
        uuid=uuid,
        item_type="function_call_output",
        item_data={"call_id": call_id, "output": _tool_output_text(data)},
        response_id=response_id,
    )


def _tool_output_text(data: dict[str, object]) -> str:
    """Return display text for a ``tool.execution_complete`` payload."""
    result = data.get("result")
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, str) and content:
            return content
    error = data.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
    return "(no output)" if data.get("success") is True else "Tool failed."


@dataclass
class _UsageRecord:
    """One model call's token usage from a ``session.usage_record`` event."""

    uuid: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    context_window: int
    model: str | None


def _event_to_usage(event: dict[str, object]) -> _UsageRecord | None:
    """Convert the main agent's ``session.usage_record`` to a usage record."""
    if event.get("type") != "session.usage_record" or event.get("agentId"):
        return None
    uuid = event.get("id")
    data = event.get("data")
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(uuid, str) or not uuid or not isinstance(usage, dict):
        return None
    model = usage.get("model")
    return _UsageRecord(
        uuid=uuid,
        input_tokens=_non_negative_int(usage.get("inputTokens")),
        output_tokens=_non_negative_int(usage.get("outputTokens")),
        cache_read_tokens=_non_negative_int(usage.get("cacheReadTokens")),
        context_window=_non_negative_int(usage.get("maxPromptTokens")),
        model=model if isinstance(model, str) and model else None,
    )


def _event_to_item(event: dict[str, object], agent_name: str) -> _MirrorItem | None:
    """Convert one events.jsonl record to a mirror item, or ``None`` to skip it."""
    etype = event.get("type")
    if etype in ("tool.execution_start", "tool.execution_complete"):
        uuid = event.get("id")
        data = event.get("data")
        if not isinstance(uuid, str) or not uuid or not isinstance(data, dict):
            return None
        # A sub-agent's tools belong to that agent's own transcript.
        if event.get("agentId"):
            return None
        return _tool_event_to_item(etype, uuid, data, agent_name)
    if etype not in ("user.message", "assistant.message"):
        return None
    if event.get("agentId"):
        return None  # a sub-agent's message, not this session's reply
    uuid = event.get("id")
    if not isinstance(uuid, str) or not uuid:
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    if etype == "user.message" and data.get("source") == "memory":
        return None  # framework-internal memory injection, not user prose
    content = data.get("content")
    text = _ATTACHMENT_MARKER_RE.sub(
        "", content.strip() if isinstance(content, str) else ""
    ).strip()
    if not text:
        return None  # tool-only turn / memory row with no prose
    response_id = f"copilot:{uuid}"
    if etype == "user.message":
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


def _event_to_terminal(
    event: dict[str, object],
    last_assistant_text: str,
) -> _TerminalStatus | None:
    """Convert copilot's turn boundary or turn error to a session status edge.

    ``assistant.turn_end`` fires once per turn (tool-use cycles included — it
    closes the whole interaction, not a single model invocation).
    ``session.error`` ends a turn that failed, e.g. an exhausted quota; the
    Copilot SDK treats it as terminal too. ``session.shutdown`` is treated as
    terminal so the session can't look mid-turn after the TUI exits.
    """
    event_type = event.get("type")
    if event_type not in ("assistant.turn_end", "session.shutdown", "session.error"):
        return None
    uuid = event.get("id")
    if not isinstance(uuid, str) or not uuid:
        return None
    # Only the main agent's events carry no agentId; a sub-agent's turn end
    # or error must not end this session's turn.
    if event.get("agentId"):
        return None
    if event_type == "session.error":
        return _TerminalStatus(
            uuid=uuid,
            status="failed",
            output=_session_error_text(event.get("data")),
            response_id=f"copilot:{uuid}",
        )
    return _TerminalStatus(
        uuid=uuid,
        status="idle",
        output=last_assistant_text or None,
        response_id=f"copilot:{uuid}",
    )


def _session_error_text(data: object) -> str:
    """Return the user-facing text of a ``session.error`` payload."""
    if isinstance(data, dict):
        message = data.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        error_type = data.get("errorType")
        if isinstance(error_type, str) and error_type:
            return f"Copilot reported a {error_type} error."
    return "Copilot reported an error."


def _event_to_compaction(event: dict[str, object]) -> _CompactionStatus | None:
    """Convert a ``session.compaction_*`` event to a compaction status edge."""
    event_type = event.get("type")
    if event_type == "session.compaction_start":
        status = "in_progress"
    elif event_type == "session.compaction_complete":
        data = event.get("data")
        success = data.get("success") if isinstance(data, dict) else None
        status = "completed" if success is True else "failed"
    else:
        return None
    uuid = event.get("id")
    if not isinstance(uuid, str) or not uuid:
        return None
    return _CompactionStatus(uuid=uuid, status=status)


_ForwardAction = _MirrorItem | _TerminalStatus | _CompactionStatus | _UsageRecord


def _read_new_forward_events(
    events_file: Path,
    offset: int,
    seen: Collection[str],
    agent_name: str,
    last_assistant_text: str,
) -> tuple[list[_ForwardAction], int, str]:
    """Read mirror items and terminal/compaction records in wire order past *offset*."""
    try:
        size = events_file.stat().st_size
    except OSError:
        return [], offset, last_assistant_text
    if size < offset:
        offset = 0
        last_assistant_text = ""
    if size == offset:
        return [], offset, last_assistant_text
    try:
        with open(events_file, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size - offset)
    except OSError:
        return [], offset, last_assistant_text
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], offset, last_assistant_text
    consumed = data[: last_nl + 1]
    new_offset = offset + len(consumed)
    actions: list[_ForwardAction] = []
    encountered = set(seen)
    for raw in consumed.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        item = _event_to_item(event, agent_name)
        if item is not None and item.uuid not in encountered:
            actions.append(item)
            encountered.add(item.uuid)
            last_assistant_text = _assistant_text_after_action(last_assistant_text, item)
            continue
        terminal = _event_to_terminal(event, last_assistant_text)
        if terminal is not None and terminal.uuid not in encountered:
            actions.append(terminal)
            encountered.add(terminal.uuid)
            last_assistant_text = ""
            continue
        compaction = _event_to_compaction(event)
        if compaction is not None and compaction.uuid not in encountered:
            actions.append(compaction)
            encountered.add(compaction.uuid)
            continue
        usage = _event_to_usage(event)
        if usage is not None and usage.uuid not in encountered:
            actions.append(usage)
            encountered.add(usage.uuid)
    return actions, new_offset, last_assistant_text


def _assistant_text_after_action(current: str, action: _ForwardAction) -> str:
    """Return the assistant buffer after one successfully delivered action."""
    if not isinstance(action, _MirrorItem):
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
    resp = await wait_out_rate_limits(
        lambda: client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": item.item_type,
                    "item_data": item.item_data,
                    "response_id": item.response_id,
                },
            },
        ),
        budget_s=_POST_TIMEOUT_S,
    )
    resp.raise_for_status()


async def _post_external_session_status(
    client: httpx.AsyncClient, *, session_id: str, terminal: _TerminalStatus
) -> None:
    """POST one authoritative copilot terminal edge."""
    data: dict[str, object] = {
        "status": terminal.status,
        "response_id": terminal.response_id,
    }
    if terminal.output is not None:
        data["output"] = terminal.output
    resp = await wait_out_rate_limits(
        lambda: client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_session_status", "data": data},
        ),
        budget_s=_POST_TIMEOUT_S,
    )
    resp.raise_for_status()


async def _post_external_compaction_status(
    client: httpx.AsyncClient, *, session_id: str, status: str
) -> None:
    """POST one ``external_compaction_status`` event; the server republishes the SSE."""
    resp = await wait_out_rate_limits(
        lambda: client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_compaction_status", "data": {"status": status}},
        ),
        budget_s=_POST_TIMEOUT_S,
    )
    resp.raise_for_status()


async def _post_external_session_usage(
    client: httpx.AsyncClient, *, session_id: str, state: _ForwardState, usage: _UsageRecord
) -> None:
    """POST the session's token totals after *usage*, and its context occupancy."""
    data: dict[str, object] = {
        "cumulative_input_tokens": state.input_tokens + usage.input_tokens,
        "cumulative_output_tokens": state.output_tokens + usage.output_tokens,
        "cumulative_cache_read_input_tokens": state.cache_read_tokens + usage.cache_read_tokens,
        # The latest call's prompt is the context the model just saw.
        "context_tokens": usage.input_tokens + usage.output_tokens,
    }
    if usage.context_window:
        data["context_window"] = usage.context_window
    if usage.model:
        data["model"] = usage.model
    resp = await wait_out_rate_limits(
        lambda: client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_session_usage", "data": data},
        ),
        budget_s=_POST_TIMEOUT_S,
    )
    resp.raise_for_status()


async def _deliver_forward_actions(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    state: _ForwardState,
    actions: list[_ForwardAction],
) -> None:
    """Deliver actions in order and durably commit each successful POST."""
    seen = _new_seen(state.seen_uuids)
    for action in actions:
        if isinstance(action, _MirrorItem):
            await _post_conversation_item(client, session_id=session_id, item=action)
        elif isinstance(action, _TerminalStatus):
            await _post_external_session_status(client, session_id=session_id, terminal=action)
        elif isinstance(action, _UsageRecord):
            await _post_external_session_usage(
                client, session_id=session_id, state=state, usage=action
            )
            # Count a record only once its totals have been posted.
            state.input_tokens += action.input_tokens
            state.output_tokens += action.output_tokens
            state.cache_read_tokens += action.cache_read_tokens
        else:
            await _post_external_compaction_status(
                client, session_id=session_id, status=action.status
            )
        seen[action.uuid] = None
        state.seen_uuids = list(seen)
        state.last_assistant_text = _assistant_text_after_action(state.last_assistant_text, action)
        # Keep the prior offset until every action from this read is delivered.
        # On a later POST failure, retry re-reads the batch but skips each
        # already-delivered uuid while retaining the assistant output.
        _write_state(bridge_dir, state)


async def forward_copilot_events_to_session(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    events_file: Path,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Tail copilot's ``events.jsonl`` and mirror new messages into the session.

    Polls the event file past a persisted byte offset, posting each new
    user/assistant message as an ``external_conversation_item``. The offset +
    dedup set are persisted to ``bridge_dir`` so a supervisor restart resumes
    without re-posting.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP headers (auth normally via ``auth``).
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: The copilot-native bridge dir (holds the persisted cursor).
    :param agent_name: Agent label stamped on mirrored assistant items.
    :param events_file: copilot ``events.jsonl`` path (under ``COPILOT_HOME``).
    :param poll_interval_s: Seconds between event-file polls.
    :param auth: Optional refresh-capable httpx Auth for remote deployments.
    :returns: Never normally returns; cancel the task to stop it.
    """
    state = _read_state(bridge_dir)
    timeout = httpx.Timeout(_POST_TIMEOUT_S)
    from omnigent.cli_auth import open_server_client

    async with open_server_client(base_url, headers=headers, auth=auth, timeout=timeout) as client:
        while True:
            try:
                actions, new_offset, next_assistant_text = await asyncio.to_thread(
                    _read_new_forward_events,
                    events_file,
                    state.offset,
                    _new_seen(state.seen_uuids),
                    agent_name,
                    state.last_assistant_text,
                )
                await _deliver_forward_actions(
                    client,
                    session_id=session_id,
                    bridge_dir=bridge_dir,
                    state=state,
                    actions=actions,
                )
                state.offset = new_offset
                state.last_assistant_text = next_assistant_text
                _write_state(bridge_dir, state)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception(
                    "copilot forwarder poll failed; session=%s bridge_dir=%s",
                    session_id,
                    bridge_dir,
                )
            await asyncio.sleep(poll_interval_s)


def _supervisor_monotonic() -> float:
    import time

    return time.monotonic()


async def _supervisor_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def supervise_copilot_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    events_file: Path,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Run :func:`forward_copilot_events_to_session` with crash-restart backoff.

    Self-healing: any non-cancellation error is logged and the forwarder is
    restarted after exponential backoff (reset after a healthy uptime). The
    persisted cursor makes a restart resume without re-posting.

    :returns: Never normally returns; cancel the task to stop it.
    """
    backoff_s = _SUPERVISOR_INITIAL_BACKOFF_S
    while True:
        crash_exc: BaseException | None = None
        run_started_at = _supervisor_monotonic()
        try:
            await forward_copilot_events_to_session(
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
                "copilot forwarder returned unexpectedly; restarting; session=%s bridge_dir=%s",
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
                "copilot forwarder crashed; restarting in %.1fs; session=%s bridge_dir=%s",
                backoff_s,
                session_id,
                bridge_dir,
                exc_info=crash_exc,
            )
        await _supervisor_sleep(backoff_s)
        backoff_s = min(backoff_s * 2.0, _SUPERVISOR_MAX_BACKOFF_S)
