"""TUI→web forwarder for the genie-native harness.

The ``omnigent run --harness genie-native`` wrapper launches the real ``genie`` TUI in a
runner-owned tmux pane, and :mod:`omnigent.harnesses.genie_native.bridge`
injects web-UI messages via tmux paste. The *embedded terminal* is then the
only surface that reflects the agent's work — the Omnigent conversation view
stays empty because nothing mirrors the transcript back into the session.

This module is that missing mirror — the genie analog of
:mod:`omnigent.harnesses.qwen_native.forwarder`. Genie persists a structured
**codex-style rollout** under
``$GENIE_HOME/sessions/<Y>/<M>/<D>/rollout-<ts>-<uuid>.jsonl`` (verified

Genie writes **codex-style session rollouts** at
``$GENIE_HOME/sessions/<Y>/<M>/<D>/rollout-<ts>-<uuid>.jsonl`` (verified
against ``genie`` v0.4.1): we tail the file by byte offset and POST each new
user/assistant message as an ``external_conversation_item`` (which also seeds
the session title).

Records consumed (others are ignored defensively):

- ``response_item`` ``{"type":"message","role":"user", ...}`` — mirrored when
  an ``input_text`` part is non-empty and not an injected context block
  (``<environment_context>`` / ``<databricks_session_context>`` / …).
- ``response_item`` ``{"type":"message","role":"assistant", ...}`` — only the
  ``output_text`` parts mirror; ``custom_tool_call`` items render in the
  embedded pane. ``role="developer"`` rows are skipped.
- ``event_msg`` ``{"type":"task_complete",...}`` — the authoritative turn
  boundary (``last_agent_message`` carries the final text); posts
  ``external_session_status`` ``idle``. ``turn_aborted`` (Esc interrupt) is
  terminal too.
- ``event_msg`` ``{"type":"compacted"}`` — posted as
  ``external_compaction_status`` ``completed``; ``compaction_started`` /
  ``context_compaction_started`` map to ``in_progress`` defensively.

Message payloads carry an ``id`` (``msg_…``) that doubles as the dedup key +
response_id namespace (``genie:<id>``); ``event_msg`` rows (which carry no
``id``) dedup on a synthetic ``line:<ordinal>`` key — the file is append-only
so ordinals are stable.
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

#: Seconds between event-file polls. genie flushes events per step, so a
#: sub-second cadence keeps the mirrored chat tracking the terminal.
_DEFAULT_POLL_INTERVAL_S = 0.4
_POST_TIMEOUT_S = 30.0

# Supervisor backoff (mirrors qwen_native_forwarder.supervise_genie_forwarder).
_SUPERVISOR_INITIAL_BACKOFF_S = 1.0
_SUPERVISOR_MAX_BACKOFF_S = 30.0
_SUPERVISOR_HEALTHY_UPTIME_S = 60.0

_STATE_FILE = "genie_forwarder.json"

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
    """Durable forwarder cursor, persisted to ``bridge_dir/genie_forwarder.json``.

    :param offset: Byte offset into ``rollout file`` already consumed. The file
        is append-only across launches (unlike qwen's per-launch bridge file),
        so the cursor survives resume; ``size < offset`` still resets to 0 as a
        defensive truncation check.
    :param seen_uuids: Recently posted event ids, for idempotent dedup across a
        truncation/restart. Bounded to the most recent entries.
    :param last_assistant_text: Most recent mirrored assistant text, used as the
        ``output`` on the turn-end status edge.
    """

    offset: int = 0
    seen_uuids: list[str] | None = None
    last_assistant_text: str = ""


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
    )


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
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp, bridge_dir / _STATE_FILE)
        return True
    except OSError:
        _logger.warning("genie forwarder could not persist state to %s", bridge_dir, exc_info=True)
        return False


def clear_genie_bridge_state(bridge_dir: Path) -> None:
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
    """One authoritative genie turn-completion record."""

    uuid: str
    status: str
    output: str | None
    response_id: str


@dataclass
class _CompactionStatus:
    """One compaction edge to POST (``in_progress`` / ``completed`` / ``failed``)."""

    uuid: str
    status: str


#: ``role="user"`` input_text prefixes that are injected context, not prose.
_CONTEXT_PREFIXES = (
    "<environment_context>",
    "<user_instructions>",
    "<databricks_session_context>",
    "<multi_agent_mode>",
)


def _content_texts(payload: dict[str, object]) -> list[str]:
    """Extract ``text`` strings from a rollout message payload's ``content``."""
    content = payload.get("content")
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for part in content:
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and text:
                texts.append(text)
    return texts


def _event_to_item(event: dict[str, object], agent_name: str) -> _MirrorItem | None:
    """Convert one ``response_item`` message record to a mirror item, or skip."""
    if event.get("type") != "response_item":
        return None
    data = event.get("payload")
    if not isinstance(data, dict) or data.get("type") != "message":
        return None
    uuid = data.get("id")
    if not isinstance(uuid, str) or not uuid:
        return None
    role = data.get("role")
    if role not in ("user", "assistant"):
        return None
    texts = _content_texts(data)
    if role == "user":
        texts = [t for t in texts if not t.lstrip().startswith(_CONTEXT_PREFIXES)]
    text = _ATTACHMENT_MARKER_RE.sub("", "\n\n".join(texts)).strip()
    if not text:
        return None
    response_id = f"genie:{uuid}"
    if role == "user":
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
    """Convert a genie turn boundary to a session status edge.

    ``task_complete`` fires once per turn and carries ``last_agent_message``;
    ``turn_aborted`` (Esc interrupt) is terminal too — both close the
    interaction the same way copilot's ``assistant.turn_end`` does.
    ``event_msg`` rows carry no ``id``, so the caller dedups on the synthetic
    ``line:<ordinal>`` key it stamps here.
    """
    if event.get("type") != "event_msg":
        return None
    data = event.get("payload")
    if not isinstance(data, dict):
        return None
    if data.get("type") not in ("task_complete", "turn_aborted"):
        return None
    output = data.get("last_agent_message")
    return _TerminalStatus(
        uuid=f"line:{event.get('_ordinal')}",
        status="idle",
        output=output if isinstance(output, str) and output else (last_assistant_text or None),
        response_id=f"genie:turn:{data.get('turn_id') or event.get('_ordinal')}",
    )


def _event_to_compaction(event: dict[str, object]) -> _CompactionStatus | None:
    """Convert a compaction ``event_msg`` to a compaction status edge."""
    if event.get("type") != "event_msg":
        return None
    data = event.get("payload")
    if not isinstance(data, dict):
        return None
    ptype = data.get("type")
    if ptype in ("compaction_started", "context_compaction_started"):
        status = "in_progress"
    elif ptype in ("compacted", "compaction_completed", "context_compacted"):
        status = "completed"
    else:
        return None
    return _CompactionStatus(uuid=f"line:{event.get('_ordinal')}", status=status)


_ForwardAction = _MirrorItem | _TerminalStatus | _CompactionStatus


def _read_new_forward_events(
    rollout_file: Path,
    offset: int,
    seen: Collection[str],
    agent_name: str,
    last_assistant_text: str,
) -> tuple[list[_ForwardAction], int, str]:
    """Read mirror items and terminal/compaction records in wire order past *offset*.

    Each decoded record is stamped with a ``_ordinal`` (its 0-based line index
    in the file — stable across re-reads since rollouts are append-only) so
    ``event_msg`` rows, which carry no ``id``, still get a dedupable uuid.
    """
    try:
        size = rollout_file.stat().st_size
    except OSError:
        return [], offset, last_assistant_text
    if size < offset:
        offset = 0
        last_assistant_text = ""
    if size == offset:
        return [], offset, last_assistant_text
    try:
        with open(rollout_file, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size - offset)
    except OSError:
        return [], offset, last_assistant_text
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], offset, last_assistant_text
    consumed = data[: last_nl + 1]
    new_offset = offset + len(consumed)
    # Line index of the first consumed record (needed for synthetic uuids).
    try:
        with open(rollout_file, "rb") as fh:
            fh.seek(0)
            ordinal = fh.read(offset).count(b"\n") if offset else 0
    except OSError:
        ordinal = 0
    actions: list[_ForwardAction] = []
    encountered = set(seen)
    for raw in consumed.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            ordinal += 1
            continue
        if not isinstance(event, dict):
            ordinal += 1
            continue
        event["_ordinal"] = ordinal
        ordinal += 1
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
    """POST one authoritative genie terminal edge."""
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


async def forward_genie_events_to_session(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    rollout_file: Path,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Tail genie's ``rollout file`` and mirror new messages into the session.

    Polls the event file past a persisted byte offset, posting each new
    user/assistant message as an ``external_conversation_item``. The offset +
    dedup set are persisted to ``bridge_dir`` so a supervisor restart resumes
    without re-posting.

    :param base_url: Omnigent server base URL.
    :param headers: Static HTTP headers (auth normally via ``auth``).
    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: The genie-native bridge dir (holds the persisted cursor).
    :param agent_name: Agent label stamped on mirrored assistant items.
    :param rollout_file: genie ``rollout file`` path (under ``GENIE_HOME``).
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
                    rollout_file,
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
                    "genie forwarder poll failed; session=%s bridge_dir=%s",
                    session_id,
                    bridge_dir,
                )
            await asyncio.sleep(poll_interval_s)


def _supervisor_monotonic() -> float:
    import time

    return time.monotonic()


async def _supervisor_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def supervise_genie_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    agent_name: str,
    rollout_file: Path,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    auth: httpx.Auth | None = None,
) -> None:
    """Run :func:`forward_genie_events_to_session` with crash-restart backoff.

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
            await forward_genie_events_to_session(
                base_url=base_url,
                headers=headers,
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name=agent_name,
                rollout_file=rollout_file,
                poll_interval_s=poll_interval_s,
                auth=auth,
            )
            _logger.warning(
                "genie forwarder returned unexpectedly; restarting; session=%s bridge_dir=%s",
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
                "genie forwarder crashed; restarting in %.1fs; session=%s bridge_dir=%s",
                backoff_s,
                session_id,
                bridge_dir,
                exc_info=crash_exc,
            )
        await _supervisor_sleep(backoff_s)
        backoff_s = min(backoff_s * 2.0, _SUPERVISOR_MAX_BACKOFF_S)
