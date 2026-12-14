"""TUI->web transcript forwarder for the prime-native harness.

Tails the ``prime-agent`` JSONL session log under ``~/.prime/agent/sessions/``
and mirrors every user message, assistant message, reasoning block, tool call,
tool result, model change, and token/cost usage update into the Omnigent
session via ``POST /v1/sessions/{session_id}/events``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from omnigent.harnesses.prime_native.bridge import (
    discover_prime_session,
    read_prime_session_info,
    read_tmux_info,
)

_logger = logging.getLogger(__name__)

_STATE_FILE = "forwarder_state.json"
_POLL_INTERVAL_S = 0.35
_DISCOVERY_INTERVAL_S = 0.5
_RETRY_BACKOFF_S = 2.0
_MAX_SEEN_IDS = 4096
_EXTERNAL_OUTPUT_REASONING_DELTA = "external_output_reasoning_delta"
_OSC_7501_APP = "prime-agent"
_DAEMON_CLIENT_MSG_RE = re.compile(
    r"\[agent-message from daemon-client [^\]]+\]\s*\n\n(.+)",
    re.DOTALL,
)


def _extract_daemon_client_user_text(entry: dict[str, Any]) -> str | None:
    """Extract user message body from a ``prime-agent send`` inbox notice.

    When Omnigent injects a web-UI turn via ``prime-agent send [--steer]``,
    prime-agent records the delivered message in JSONL as a
    ``custom_message`` with ``customType == "inbox_notice"`` wrapped in an
    ``[agent-message from daemon-client <uuid>]`` envelope rather than a
    ``role == "user"`` message. Unwrapping it here lets the Omnigent web UI
    reconcile the optimistic user bubble and track the active turn.
    """
    if entry.get("type") != "custom_message" or entry.get("customType") != "inbox_notice":
        return None
    raw_content = _extract_text_parts(entry.get("content"))
    if not raw_content:
        return None
    match = _DAEMON_CLIENT_MSG_RE.search(raw_content)
    if not match:
        return None
    body = match.group(1).strip()
    return body or None


def _emit_osc_7501(bridge_dir: Path, status: str) -> None:
    """Relay OSC 7501 program status to attached tmux client TTYs (e.g. herdr2).

    Prime Agent's own OSC 7501 startup probe is swallowed by tmux, so it never
    emits OSC 7501 inside ``omni prime``. Writing the standard sequence
    directly to each attached tmux client TTY restores working/done indicators
    in outer terminal managers that support OSC 7501 while terminals that do
    not recognize OSC 7501 silently ignore it.
    """
    word = "working" if status == "running" else "done"
    tmux_info = read_tmux_info(bridge_dir)
    if not tmux_info:
        return
    socket_path = tmux_info.get("socket_path", "")
    target = tmux_info.get("target", "")
    if not socket_path or not target:
        return
    session_name = target.split(":", 1)[0]
    try:
        proc = subprocess.run(
            [
                "tmux",
                "-S",
                socket_path,
                "list-clients",
                "-t",
                session_name,
                "-F",
                "#{client_tty}",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if proc.returncode != 0:
        return
    seq = f"\x1b]7501;state={word}:app={_OSC_7501_APP}\x1b\\".encode("ascii")
    for raw_tty in proc.stdout.splitlines():
        tty_path = raw_tty.strip()
        if not tty_path:
            continue
        with contextlib.suppress(OSError), open(tty_path, "wb") as fh:
            fh.write(seq)


@dataclass
class _ForwardState:
    prime_session_id: str | None = None
    session_file: str | None = None
    byte_offset: int = 0
    seen_ids: list[str] = field(default_factory=list)
    cumulative_input_tokens: int = 0
    cumulative_output_tokens: int = 0
    cumulative_cost_usd: float = 0.0
    last_model: str | None = None
    active_turn_response_id: str | None = None
    external_id_persisted: bool = False


@dataclass(frozen=True)
class _MirrorItem:
    item_type: str
    item_data: dict[str, Any]
    response_id: str


def _read_state(bridge_dir: Path) -> _ForwardState:
    path = bridge_dir / _STATE_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _ForwardState()
    if not isinstance(raw, dict):
        return _ForwardState()
    seen = raw.get("seen_ids")
    seen_list = [s for s in seen if isinstance(s, str)] if isinstance(seen, list) else []
    return _ForwardState(
        prime_session_id=raw.get("prime_session_id")
        if isinstance(raw.get("prime_session_id"), str)
        else None,
        session_file=raw.get("session_file") if isinstance(raw.get("session_file"), str) else None,
        byte_offset=int(raw.get("byte_offset", 0))
        if isinstance(raw.get("byte_offset"), int)
        else 0,
        seen_ids=seen_list[-_MAX_SEEN_IDS:],
        cumulative_input_tokens=int(raw.get("cumulative_input_tokens", 0)),
        cumulative_output_tokens=int(raw.get("cumulative_output_tokens", 0)),
        cumulative_cost_usd=float(raw.get("cumulative_cost_usd", 0.0)),
        last_model=raw.get("last_model") if isinstance(raw.get("last_model"), str) else None,
        active_turn_response_id=(
            raw.get("active_turn_response_id")
            if isinstance(raw.get("active_turn_response_id"), str)
            else None
        ),
        external_id_persisted=bool(raw.get("external_id_persisted", False)),
    )


def _write_state(bridge_dir: Path, state: _ForwardState) -> None:
    bridge_dir.mkdir(parents=True, exist_ok=True)
    path = bridge_dir / _STATE_FILE
    payload = {
        "prime_session_id": state.prime_session_id,
        "session_file": state.session_file,
        "byte_offset": state.byte_offset,
        "seen_ids": state.seen_ids[-_MAX_SEEN_IDS:],
        "cumulative_input_tokens": state.cumulative_input_tokens,
        "cumulative_output_tokens": state.cumulative_output_tokens,
        "cumulative_cost_usd": state.cumulative_cost_usd,
        "last_model": state.last_model,
        "active_turn_response_id": state.active_turn_response_id,
        "external_id_persisted": state.external_id_persisted,
    }
    tmp = path.with_name(f".{_STATE_FILE}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()


def clear_prime_bridge_state(bridge_dir: Path) -> None:
    """Drop stale forwarder cursor state before a fresh terminal launch."""
    with contextlib.suppress(OSError):
        (bridge_dir / _STATE_FILE).unlink()


def _extract_text_parts(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text", None):
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
    return "\n".join(parts).strip()


def _parse_jsonl_entry(
    entry: dict[str, Any],
    *,
    agent_name: str,
    state: _ForwardState,
) -> tuple[
    list[_MirrorItem],
    dict[str, Any] | None,  # usage_event
    str | None,  # model_event
    tuple[str, str | None] | None,  # (status, response_id)
]:
    """Convert one prime-agent JSONL line into Omnigent session events."""
    etype = entry.get("type")
    entry_id = str(entry.get("id") or "")

    if etype == "model_change":
        provider = entry.get("provider")
        model_id = entry.get("modelId")
        if isinstance(model_id, str) and model_id.strip():
            full = f"{provider}/{model_id}" if isinstance(provider, str) and provider else model_id
            return [], None, full, None
        return [], None, None, None

    daemon_user_text = _extract_daemon_client_user_text(entry)
    if daemon_user_text is not None:
        turn_resp_id = f"prime_turn_{entry_id or time.monotonic_ns()}"
        state.active_turn_response_id = turn_resp_id
        item = _MirrorItem(
            item_type="message",
            item_data={
                "role": "user",
                "content": [{"type": "input_text", "text": daemon_user_text}],
            },
            response_id=turn_resp_id,
        )
        return [item], None, None, ("running", turn_resp_id)

    if etype != "message":
        return [], None, None, None

    msg = entry.get("message")
    if not isinstance(msg, dict):
        return [], None, None, None

    role = msg.get("role")
    content = msg.get("content")
    response_id = state.active_turn_response_id or f"prime:{entry_id or time.monotonic_ns()}"

    if role == "user":
        text = _extract_text_parts(content)
        if not text:
            return [], None, None, None
        turn_resp_id = f"prime_turn_{entry_id or time.monotonic_ns()}"
        state.active_turn_response_id = turn_resp_id
        item = _MirrorItem(
            item_type="message",
            item_data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            response_id=turn_resp_id,
        )
        return [item], None, None, ("running", turn_resp_id)

    if role == "assistant":
        started_turn = False
        if state.active_turn_response_id is None:
            turn_resp_id = f"prime_turn_{entry_id or time.monotonic_ns()}"
            state.active_turn_response_id = turn_resp_id
            response_id = turn_resp_id
            started_turn = True
        items: list[_MirrorItem] = []
        thinking_parts: list[str] = []
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []

        if isinstance(content, str) and content.strip():
            text_parts.append(content.strip())
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    t = block.get("thinking") or block.get("text")
                    if isinstance(t, str) and t.strip():
                        thinking_parts.append(t.strip())
                elif btype == "text":
                    t = block.get("text")
                    if isinstance(t, str) and t.strip():
                        text_parts.append(t.strip())
                elif btype == "toolCall":
                    tool_calls.append(block)

        if thinking_parts:
            items.append(
                _MirrorItem(
                    item_type=_EXTERNAL_OUTPUT_REASONING_DELTA,
                    item_data={"delta": "\n\n".join(thinking_parts), "started": True},
                    response_id=response_id,
                )
            )
        if text_parts:
            items.append(
                _MirrorItem(
                    item_type="message",
                    item_data={
                        "role": "assistant",
                        "agent": agent_name,
                        "content": [{"type": "output_text", "text": "\n\n".join(text_parts)}],
                    },
                    response_id=response_id,
                )
            )
        for tc in tool_calls:
            call_id = str(tc.get("id") or "")
            name = str(tc.get("name") or "")
            raw_args = tc.get("arguments")
            if isinstance(raw_args, str):
                args_str = raw_args
            else:
                try:
                    args_str = json.dumps(raw_args if raw_args is not None else {})
                except (TypeError, ValueError):
                    args_str = "{}"
            if call_id and name:
                items.append(
                    _MirrorItem(
                        item_type="function_call",
                        item_data={
                            "agent": agent_name,
                            "name": name,
                            "arguments": args_str,
                            "call_id": call_id,
                        },
                        response_id=response_id,
                    )
                )

        # Model + usage extraction
        model_event: str | None = None
        provider = msg.get("provider")
        model_id = msg.get("model")
        if isinstance(model_id, str) and model_id.strip():
            model_event = (
                f"{provider}/{model_id}" if isinstance(provider, str) and provider else model_id
            )

        usage_event: dict[str, Any] | None = None
        usage = msg.get("usage")
        if isinstance(usage, dict):
            in_tok = int(usage.get("input") or 0)
            out_tok = int(usage.get("output") or 0)
            cache_read = int(usage.get("cacheRead") or 0)
            cache_write = int(usage.get("cacheWrite") or 0)
            cost_obj = usage.get("cost")
            step_cost = float(cost_obj.get("total") or 0.0) if isinstance(cost_obj, dict) else 0.0

            state.cumulative_input_tokens += in_tok + cache_read + cache_write
            state.cumulative_output_tokens += out_tok
            state.cumulative_cost_usd += step_cost
            context_tokens = in_tok + cache_read + cache_write

            usage_event = {
                "cumulative_input_tokens": state.cumulative_input_tokens,
                "cumulative_output_tokens": state.cumulative_output_tokens,
                "cumulative_cost_usd": round(state.cumulative_cost_usd, 6),
                "context_tokens": context_tokens,
            }
            if model_event:
                usage_event["model"] = model_event

        stop_reason = msg.get("stopReason")
        status_edge: tuple[str, str | None] | None = None
        if not tool_calls and stop_reason not in ("toolUse", "tool_use"):
            status_edge = ("idle", response_id)
            state.active_turn_response_id = None
        elif started_turn:
            status_edge = ("running", response_id)

        return items, usage_event, model_event, status_edge

    if role == "toolResult":
        call_id = msg.get("toolCallId")
        if isinstance(call_id, str) and call_id:
            output = _extract_text_parts(content)
            return (
                [
                    _MirrorItem(
                        item_type="function_call_output",
                        item_data={"call_id": call_id, "output": output},
                        response_id=response_id,
                    )
                ],
                None,
                None,
                None,
            )

    return [], None, None, None


async def _post_event(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    event_type: str,
    data: dict[str, Any],
) -> None:
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": event_type, "data": data},
    )
    resp.raise_for_status()


async def _post_mirror_item(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    item: _MirrorItem,
) -> None:
    if item.item_type == _EXTERNAL_OUTPUT_REASONING_DELTA:
        await _post_event(
            client,
            session_id=session_id,
            event_type=_EXTERNAL_OUTPUT_REASONING_DELTA,
            data=item.item_data,
        )
        return
    await _post_event(
        client,
        session_id=session_id,
        event_type="external_conversation_item",
        data={
            "item_type": item.item_type,
            "item_data": item.item_data,
            "response_id": item.response_id,
        },
    )


async def _persist_external_session_id(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    prime_session_id: str,
) -> bool:
    try:
        resp = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"external_session_id": prime_session_id},
        )
        return resp.status_code < 400
    except httpx.HTTPError:
        return False


def _read_new_lines(session_file: Path, offset: int) -> tuple[list[dict[str, Any]], int]:
    """Read complete newly appended JSONL records past *offset*."""
    try:
        size = session_file.stat().st_size
    except OSError:
        return [], offset
    if size <= offset:
        return [], offset
    entries: list[dict[str, Any]] = []
    new_offset = offset
    try:
        with session_file.open("rb") as fh:
            fh.seek(offset)
            while True:
                line_start = fh.tell()
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    # Incomplete line still being written; stop before it.
                    new_offset = line_start
                    break
                new_offset = fh.tell()
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    entries.append(obj)
    except OSError:
        return entries, new_offset
    return entries, new_offset


async def _run_forwarder_loop(
    *,
    base_url: str,
    headers: dict[str, str],
    auth: httpx.Auth | None,
    session_id: str,
    bridge_dir: Path,
    workspace: str,
    launch_epoch_s: float,
    agent_name: str,
    explicit_session_id: str | None = None,
) -> None:
    state = _read_state(bridge_dir)
    seen_set = set(state.seen_ids)

    async with httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        auth=auth,
        timeout=httpx.Timeout(15.0),
    ) as client:
        # Phase 1: discover & bind the prime-agent JSONL session file.
        while state.session_file is None or not Path(state.session_file).is_file():
            found = await asyncio.to_thread(
                discover_prime_session,
                workspace=workspace,
                launch_epoch_s=launch_epoch_s,
                bridge_dir=bridge_dir,
                owner_id=session_id,
                explicit_session_id=explicit_session_id,
            )
            if found is not None:
                state.prime_session_id = found["prime_session_id"]
                state.session_file = found["session_file"]
                _write_state(bridge_dir, state)
                break
            await asyncio.sleep(_DISCOVERY_INTERVAL_S)

        assert state.session_file is not None
        session_file = Path(state.session_file)

        # Persist external_session_id so omni resume / fork knows this prime session.
        if state.prime_session_id and not state.external_id_persisted:
            ok = await _persist_external_session_id(
                client,
                session_id=session_id,
                prime_session_id=state.prime_session_id,
            )
            if ok:
                state.external_id_persisted = True
                _write_state(bridge_dir, state)

        # Phase 2: tail the JSONL file and forward new entries.
        last_osc_status: str | None = None
        while True:
            # Refresh session info if another process updated activeSessionId.
            if not state.external_id_persisted:
                info = read_prime_session_info(bridge_dir)
                if info and info.get("prime_session_id"):
                    state.prime_session_id = info["prime_session_id"]
                    if await _persist_external_session_id(
                        client,
                        session_id=session_id,
                        prime_session_id=state.prime_session_id,
                    ):
                        state.external_id_persisted = True
                        _write_state(bridge_dir, state)

            entries, next_offset = await asyncio.to_thread(
                _read_new_lines, session_file, state.byte_offset
            )
            if entries:
                batch_osc_status: str | None = None
                for entry in entries:
                    eid = entry.get("id")
                    if isinstance(eid, str) and eid:
                        if eid in seen_set:
                            continue
                        seen_set.add(eid)
                        state.seen_ids.append(eid)

                    items, usage_event, model_event, status_edge = _parse_jsonl_entry(
                        entry,
                        agent_name=agent_name,
                        state=state,
                    )

                    if model_event and model_event != state.last_model:
                        with contextlib.suppress(httpx.HTTPError):
                            await _post_event(
                                client,
                                session_id=session_id,
                                event_type="external_model_change",
                                data={"model": model_event},
                            )
                            state.last_model = model_event

                    if status_edge is not None and status_edge[0] == "running":
                        with contextlib.suppress(httpx.HTTPError):
                            status_data: dict[str, Any] = {"status": "running"}
                            if status_edge[1] is not None:
                                status_data["response_id"] = status_edge[1]
                            await _post_event(
                                client,
                                session_id=session_id,
                                event_type="external_session_status",
                                data=status_data,
                            )

                    for item in items:
                        await _post_mirror_item(client, session_id=session_id, item=item)

                    if usage_event is not None:
                        with contextlib.suppress(httpx.HTTPError):
                            await _post_event(
                                client,
                                session_id=session_id,
                                event_type="external_session_usage",
                                data=usage_event,
                            )

                    if status_edge is not None:
                        batch_osc_status = status_edge[0]
                    if status_edge is not None and status_edge[0] == "idle":
                        with contextlib.suppress(httpx.HTTPError):
                            status_data = {"status": "idle"}
                            if status_edge[1] is not None:
                                status_data["response_id"] = status_edge[1]
                            await _post_event(
                                client,
                                session_id=session_id,
                                event_type="external_session_status",
                                data=status_data,
                            )

                if batch_osc_status is not None and batch_osc_status != last_osc_status:
                    last_osc_status = batch_osc_status
                    await asyncio.to_thread(_emit_osc_7501, bridge_dir, batch_osc_status)

                state.byte_offset = next_offset
                _write_state(bridge_dir, state)
            elif next_offset != state.byte_offset:
                state.byte_offset = next_offset
                _write_state(bridge_dir, state)

            await asyncio.sleep(_POLL_INTERVAL_S)


async def supervise_prime_forwarder(
    *,
    base_url: str,
    headers: dict[str, str],
    auth: httpx.Auth | None,
    session_id: str,
    bridge_dir: Path,
    workspace: str,
    launch_epoch_s: float,
    agent_name: str = "prime-native-ui",
    explicit_session_id: str | None = None,
) -> None:
    """Supervise the prime-native JSONL forwarder with automatic restart."""
    while True:
        try:
            await _run_forwarder_loop(
                base_url=base_url,
                headers=headers,
                auth=auth,
                session_id=session_id,
                bridge_dir=bridge_dir,
                workspace=workspace,
                launch_epoch_s=launch_epoch_s,
                agent_name=agent_name,
                explicit_session_id=explicit_session_id,
            )
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning(
                "prime-native forwarder error for session=%s; restarting in %.1fs",
                session_id,
                _RETRY_BACKOFF_S,
                exc_info=True,
            )
            await asyncio.sleep(_RETRY_BACKOFF_S)
