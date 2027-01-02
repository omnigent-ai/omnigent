"""Unit tests for the qwen-native bridge + forwarder (the file-based core).

These cover the logic that diverges from goose-native: appending JSONL commands
to qwen's ``--input-file`` and parsing its ``--json-file`` stream-json events.
The event shapes cover qwen v0.18.1 and v0.21.14 (see
``docs/QWEN_NATIVE_DESIGN.md``).
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.qwen_native import bridge as qnb
from omnigent.harnesses.qwen_native import forwarder as fwd
from omnigent.harnesses.qwen_native.bridge import (
    BRIDGE_DIR_ENV_VAR,
    bridge_dir_for_session_id,
    build_qwen_native_spawn_env,
    events_file_path,
    input_file_path,
    prepare_bridge_files,
    qwen_session_id_for_conversation,
    qwen_session_recording_exists,
    read_tmux_info,
    submit_confirmation,
    submit_user_message,
    wait_for_ready,
    write_tmux_target,
)
from omnigent.harnesses.qwen_native.forwarder import (
    _DEDUP_WINDOW,
    _compaction_status_from_record,
    _event_to_item,
    _ForwardState,
    _new_seen,
    _read_new_compaction_statuses,
    _read_new_forward_events,
    _read_state,
    _write_state,
    clear_qwen_bridge_state,
)

_AGENT = "qwen-native-ui"


def _user_ev(uuid: str, text: str) -> dict:
    return {
        "type": "user",
        "uuid": uuid,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }


def _asst_ev(uuid: str, content: list[dict], stop_reason: str | None = None) -> dict:
    return {
        "type": "assistant",
        "uuid": uuid,
        "message": {"role": "assistant", "content": content, "stop_reason": stop_reason},
    }


def _message_stop_ev(uuid: str) -> dict:
    return {"type": "stream_event", "uuid": uuid, "event": {"type": "message_stop"}}


def _ev_bytes(obj: dict) -> bytes:
    return (json.dumps(obj) + "\n").encode("utf-8")


def test_user_event_maps_to_input_text() -> None:
    item = _event_to_item(_user_ev("u1", "hi"), _AGENT)
    assert item is not None
    assert item.response_id == "qwen:u1"
    assert item.item_data == {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}


def test_assistant_text_maps_to_output_text_and_skips_thinking() -> None:
    item = _event_to_item(
        _asst_ev(
            "a1",
            [
                {"type": "thinking", "thinking": "secret reasoning"},
                {"type": "text", "text": "Hi there!"},
            ],
        ),
        _AGENT,
    )
    assert item is not None
    assert item.item_data["role"] == "assistant"
    assert item.item_data["agent"] == _AGENT
    assert item.item_data["content"] == [{"type": "output_text", "text": "Hi there!"}]


def test_thinking_only_assistant_skipped() -> None:
    item = _event_to_item(_asst_ev("a2", [{"type": "thinking", "thinking": "x"}]), _AGENT)
    assert item is None


def test_non_message_events_ignored() -> None:
    for etype in ("system", "stream_event", "result"):
        assert _event_to_item({"type": etype, "uuid": "x"}, _AGENT) is None
    # control_request is recognized but produces no mirror item.
    control = {
        "type": "control_request",
        "request": {"subtype": "can_use_tool", "tool_name": "shell"},
        "request_id": "r1",
    }
    assert _event_to_item(control, _AGENT) is None


def test_attachment_marker_stripped() -> None:
    item = _event_to_item(_user_ev("u2", "[Attached: /tmp/x.png]\n\nlook"), _AGENT)
    assert item is not None
    assert item.item_data["content"][0]["text"] == "look"
    # Workspace-relative markers are inline "@file" mentions and stay put.
    inline = "compare [Attached: a.ts] with [Attached: b.ts]"
    item = _event_to_item(_user_ev("u5", inline), _AGENT)
    assert item is not None
    assert item.item_data["content"][0]["text"] == inline


def test_could_not_load_marker_stripped() -> None:
    # The executor types the failed-attachment placeholder into the pane,
    # so it mirrors back as user text; strip it like the path markers.
    item = _event_to_item(
        _user_ev("u3", "[Attachment photo.png could not be loaded]\n\nlook"), _AGENT
    )
    assert item is not None
    assert item.item_data["content"][0]["text"] == "look"
    # Bracketed filenames arrive pre-sanitized ("shot [final].png" →
    # "shot _final_.png"), so the marker still strips cleanly.
    item = _event_to_item(
        _user_ev("u4", "[Attachment shot _final_.png could not be loaded]\n\nlook"), _AGENT
    )
    assert item is not None
    assert item.item_data["content"][0]["text"] == "look"


def test_read_new_events_incremental_and_partial_line(tmp_path: Path) -> None:
    f = tmp_path / "out.ndjson"
    f.write_bytes(_ev_bytes(_user_ev("u1", "q")))
    items, off, _, _ = _read_new_forward_events(f, 0, set(), _AGENT, "")
    assert [i.uuid for i in items] == ["u1"]
    assert off == f.stat().st_size

    # Append a complete assistant line plus a trailing *partial* line.
    with open(f, "ab") as fh:
        fh.write(_ev_bytes(_asst_ev("a1", [{"type": "text", "text": "a"}])))
        fh.flush()
        complete_size = f.stat().st_size
        fh.write(b'{"type":"assistant","uuid":"a2"')  # no newline yet
        fh.flush()
    items, off2, _, _ = _read_new_forward_events(f, off, {"u1"}, _AGENT, "")
    assert [i.uuid for i in items] == ["a1"]
    # Offset stops at the last newline — the partial line is not consumed.
    assert off2 == complete_size


def test_read_new_events_detects_truncation(tmp_path: Path) -> None:
    f = tmp_path / "out.ndjson"
    # A long first line so the stale offset exceeds the post-truncation size.
    f.write_bytes(_ev_bytes(_user_ev("u1", "first message, intentionally long " * 4)))
    _, off, _, _ = _read_new_forward_events(f, 0, set(), _AGENT, "")
    assert off > 0
    # A relaunched terminal truncates + writes a shorter line; size < offset
    # must rewind so the fresh content is not skipped.
    f.write_bytes(_ev_bytes(_user_ev("u2", "fresh")))
    assert f.stat().st_size < off
    items, _, _, _ = _read_new_forward_events(f, off, set(), _AGENT, "")
    assert [i.uuid for i in items] == ["u2"]


def test_malformed_line_tolerated(tmp_path: Path) -> None:
    f = tmp_path / "out.ndjson"
    f.write_bytes(b"not json\n" + _ev_bytes(_user_ev("u1", "ok")))
    items, _, _, _ = _read_new_forward_events(f, 0, set(), _AGENT, "")
    assert [i.uuid for i in items] == ["u1"]


def test_forward_events_preserve_item_then_terminal_output_order(tmp_path: Path) -> None:
    """The structured result wakes only after its assistant item is available."""
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_user_ev("u1", "question"))
        + _ev_bytes(_asst_ev("a1", [{"type": "text", "text": "final answer"}]))
        + _ev_bytes(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "uuid": "r1",
            }
        )
    )

    actions, offset, buffered, stop_reason = _read_new_forward_events(events, 0, set(), _AGENT, "")

    assert [type(action) for action in actions] == [
        fwd._MirrorItem,
        fwd._MirrorItem,
        fwd._TerminalStatus,
    ]
    terminal = actions[-1]
    assert isinstance(terminal, fwd._TerminalStatus)
    assert terminal.status == "idle"
    assert terminal.output == "final answer"
    assert offset == events.stat().st_size
    assert buffered == ""
    assert stop_reason is None


def test_forward_events_terminal_without_pty_idle_and_failure(tmp_path: Path) -> None:
    """Wire-protocol results terminate success and error turns without PTY edges."""
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_asst_ev("a1", [{"type": "text", "text": "partial answer"}]))
        + _ev_bytes(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "result": "tool failed",
                "uuid": "r1",
            }
        )
    )

    actions, _, _, _ = _read_new_forward_events(events, 0, set(), _AGENT, "")

    terminal = actions[-1]
    assert isinstance(terminal, fwd._TerminalStatus)
    assert terminal.status == "failed"
    assert terminal.output == "tool failed"


def test_qwen_021_message_stop_completes_final_text_turn(tmp_path: Path) -> None:
    """Qwen 0.21.14 uses message_stop instead of a top-level result record."""
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_asst_ev("a1", [{"type": "text", "text": "final answer"}]))
        + _ev_bytes(_message_stop_ev("stop-1"))
    )

    actions, _, buffered, stop_reason = _read_new_forward_events(events, 0, set(), _AGENT, "")

    assert [type(action) for action in actions] == [
        fwd._MirrorItem,
        fwd._TerminalStatus,
    ]
    terminal = actions[-1]
    assert isinstance(terminal, fwd._TerminalStatus)
    assert terminal.status == "idle"
    assert terminal.output == "final answer"
    assert terminal.response_id == "qwen:stop-1"
    assert buffered == ""
    assert stop_reason is None


def test_qwen_021_message_stop_skips_tool_use_and_completes_final_turn(tmp_path: Path) -> None:
    """An intermediate tool-use message_stop must not terminalize the child."""
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(
            _asst_ev(
                "a-tool",
                [{"type": "tool_use", "id": "call-1", "name": "read_file"}],
                stop_reason="tool_use",
            )
        )
        + _ev_bytes(_message_stop_ev("stop-tool"))
        + _ev_bytes(
            {
                "type": "user",
                "uuid": "tool-result",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call-1"}],
                },
            }
        )
        + _ev_bytes(_asst_ev("a-final", [{"type": "text", "text": "done"}]))
        + _ev_bytes(_message_stop_ev("stop-final"))
    )

    actions, _, _, _ = _read_new_forward_events(events, 0, set(), _AGENT, "")
    terminals = [action for action in actions if isinstance(action, fwd._TerminalStatus)]

    assert [terminal.uuid for terminal in terminals] == ["stop-final"]
    assert terminals[0].output == "done"


def test_qwen_021_message_stop_context_survives_poll_boundary(tmp_path: Path) -> None:
    """Assistant and message_stop can land in separate forwarder polls."""
    events = tmp_path / "out.ndjson"
    events.write_bytes(_ev_bytes(_asst_ev("a1", [{"type": "text", "text": "answer"}])))

    first, offset, buffered, stop_reason = _read_new_forward_events(events, 0, set(), _AGENT, "")
    assert [action.uuid for action in first] == ["a1"]
    assert buffered == "answer"
    assert stop_reason == ""

    with open(events, "ab") as fh:
        fh.write(_ev_bytes(_message_stop_ev("stop-1")))

    second, _, buffered, stop_reason = _read_new_forward_events(
        events,
        offset,
        {"a1"},
        _AGENT,
        buffered,
        stop_reason,
    )
    assert [action.uuid for action in second] == ["stop-1"]
    terminal = second[0]
    assert isinstance(terminal, fwd._TerminalStatus)
    assert terminal.output == "answer"
    assert buffered == ""
    assert stop_reason is None


def test_qwen_021_truncation_resets_persisted_assistant_context(tmp_path: Path) -> None:
    """A fresh event file must not inherit assistant context from a prior process."""
    state = _ForwardState(
        offset=10_000,
        seen_uuids=[],
        last_assistant_text="stale answer",
        last_assistant_stop_reason="tool_use",
    )
    assert _write_state(tmp_path, state) is True
    persisted = _read_state(tmp_path)

    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_asst_ev("a-fresh", [{"type": "text", "text": "fresh answer"}]))
        + _ev_bytes(_message_stop_ev("stop-fresh"))
    )
    assert events.stat().st_size < persisted.offset

    actions, _, buffered, stop_reason = _read_new_forward_events(
        events,
        persisted.offset,
        set(persisted.seen_uuids or []),
        _AGENT,
        persisted.last_assistant_text,
        persisted.last_assistant_stop_reason,
    )

    terminals = [action for action in actions if isinstance(action, fwd._TerminalStatus)]
    assert len(terminals) == 1
    assert terminals[0].output == "fresh answer"
    assert buffered == ""
    assert stop_reason is None


def test_qwen_message_stop_api_error_turn_reports_failed(tmp_path: Path) -> None:
    """A turn whose final assistant text is a Qwen ``[API Error: ...]`` message
    terminalizes as failed, not idle.

    Qwen Code writes an unrecovered model/provider error into the turn as an
    assistant text block and ends the turn with ``message_stop`` (no error
    ``result`` record on the TUI ``--json-file`` path). Reporting that turn idle
    tells an orchestrator parent the sub-agent finished successfully.
    """
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_asst_ev("a1", [{"type": "text", "text": "[API Error: 400 upstream failure]"}]))
        + _ev_bytes(_message_stop_ev("stop-1"))
    )

    actions, _, _, _ = _read_new_forward_events(events, 0, set(), _AGENT, "")

    terminal = actions[-1]
    assert isinstance(terminal, fwd._TerminalStatus)
    assert terminal.output == "[API Error: 400 upstream failure]"
    assert terminal.status == "failed"


def test_result_is_error_is_authoritative_for_custom_success_subtype() -> None:
    terminal = fwd._event_to_terminal(
        {
            "type": "result",
            "subtype": "success_with_warnings",
            "is_error": False,
            "result": "completed with warnings",
            "uuid": "r-warning",
        },
        "",
    )

    assert terminal is not None
    assert terminal.status == "idle"
    assert terminal.output == "completed with warnings"


def test_qwen_message_stop_thinking_only_final_does_not_restate_prior_text(tmp_path: Path) -> None:
    """A turn ending on thinking-only output reports no output, not the earlier line."""
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_asst_ev("a1", [{"type": "text", "text": "earlier partial answer"}]))
        + _ev_bytes(_asst_ev("a2", [{"type": "thinking", "thinking": "final reasoning only"}]))
        + _ev_bytes(_message_stop_ev("stop-1"))
    )

    actions, _, _, _ = _read_new_forward_events(events, 0, set(), _AGENT, "")

    terminal = actions[-1]
    assert isinstance(terminal, fwd._TerminalStatus)
    assert not terminal.output


def test_forward_events_dedup_and_genuinely_empty_result(tmp_path: Path) -> None:
    """Duplicate results stay suppressed and output-free success stays explicit."""
    events = tmp_path / "out.ndjson"
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "uuid": "r-empty",
    }
    events.write_bytes(_ev_bytes(result) + _ev_bytes(result))

    actions, _, _, _ = _read_new_forward_events(events, 0, {"r-empty"}, _AGENT, "")
    assert actions == []

    actions, _, _, _ = _read_new_forward_events(events, 0, set(), _AGENT, "")
    terminals = [action for action in actions if isinstance(action, fwd._TerminalStatus)]
    assert len(terminals) == 1
    assert all(terminal.output is None for terminal in terminals)


# --- Compaction mirror (chat-recording tail) -------------------------------


def _compression_record(status: int) -> dict:
    """A qwen chat-recording ``chat_compression`` system event."""
    return {
        "type": "system",
        "subtype": "chat_compression",
        "systemPayload": {
            "info": {
                "originalTokenCount": 19398,
                "newTokenCount": 17000,
                "compressionStatus": status,
            }
        },
    }


def test_compaction_status_from_record() -> None:
    assert _compaction_status_from_record(_compression_record(1)) == "completed"
    # COMPRESSION_FAILED_* statuses → failed.
    assert _compaction_status_from_record(_compression_record(2)) == "failed"
    assert _compaction_status_from_record(_compression_record(3)) == "failed"
    # Other recording lines are ignored.
    assert _compaction_status_from_record({"type": "system", "subtype": "ui_telemetry"}) is None
    assert _compaction_status_from_record(_user_ev("u1", "hi")) is None


def test_read_new_compaction_statuses_incremental_and_ignores_other_lines(tmp_path: Path) -> None:
    rec = tmp_path / "chat.jsonl"
    # A transcript line + a successful compression record.
    rec.write_bytes(_ev_bytes(_user_ev("u1", "hi")) + _ev_bytes(_compression_record(1)))
    statuses, off = _read_new_compaction_statuses(rec, 0)
    assert statuses == ["completed"]
    assert off == rec.stat().st_size
    # No new lines → nothing.
    assert _read_new_compaction_statuses(rec, off) == ([], off)


def test_read_new_compaction_statuses_detects_truncation(tmp_path: Path) -> None:
    rec = tmp_path / "chat.jsonl"
    rec.write_bytes(_ev_bytes(_user_ev("u1", "padding line, intentionally long " * 4)))
    off = rec.stat().st_size
    # A recreated (shorter) recording must rewind so a fresh compaction is seen.
    rec.write_bytes(_ev_bytes(_compression_record(1)))
    assert rec.stat().st_size < off
    statuses, _ = _read_new_compaction_statuses(rec, off)
    assert statuses == ["completed"]


def test_read_new_compaction_statuses_missing_file(tmp_path: Path) -> None:
    # Recording not created yet → no statuses, offset unchanged (retry next poll).
    assert _read_new_compaction_statuses(tmp_path / "absent.jsonl", 0) == ([], 0)


def test_wait_for_ready_times_out_without_boot_signal(tmp_path: Path) -> None:
    bridge = tmp_path / "bridge"
    prepare_bridge_files(bridge)
    # No events written → never ready; returns False fast (tiny timeout).
    assert wait_for_ready(bridge, timeout_s=0.05, poll_interval_s=0.01) is False


def test_wait_for_ready_detects_system_event(tmp_path: Path) -> None:
    bridge = tmp_path / "bridge"
    prepare_bridge_files(bridge)
    # qwen emits a compact system/session_start as its first event.
    events_file_path(bridge).write_bytes(
        _ev_bytes({"type": "system", "subtype": "session_start", "uuid": "s1"})
    )
    assert wait_for_ready(bridge, timeout_s=1.0, poll_interval_s=0.01) is True


def test_wait_for_ready_ignores_system_substring_in_non_system_event(tmp_path: Path) -> None:
    bridge = tmp_path / "bridge"
    prepare_bridge_files(bridge)
    # An assistant event whose text payload contains the bytes '"type":"system"'
    # must NOT be read as the boot signal — readiness parses per-line and checks
    # event["type"], so a substring inside another event can't latch ready early.
    events_file_path(bridge).write_bytes(
        _ev_bytes(_asst_ev("a1", [{"type": "text", "text": 'note "type":"system" inside'}]))
    )
    assert wait_for_ready(bridge, timeout_s=0.05, poll_interval_s=0.01) is False


def test_qwen_session_id_is_deterministic_and_uuid() -> None:
    a = qwen_session_id_for_conversation("conv_abc123")
    b = qwen_session_id_for_conversation("conv_abc123")
    c = qwen_session_id_for_conversation("conv_other")
    assert a == b  # stable across calls → resume can recompute it
    assert a != c  # distinct per conversation
    # Valid UUID (qwen requires one for --session-id / --resume).
    import uuid as _uuid

    assert str(_uuid.UUID(a)) == a


def test_qwen_session_recording_exists_is_workspace_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.qwen_native.bridge import _qwen_project_slug

    monkeypatch.setenv("HOME", str(tmp_path))
    ws_a = tmp_path / "repo_a"
    ws_a.mkdir()
    ws_b = tmp_path / "repo_b"
    ws_b.mkdir()
    sid = qwen_session_id_for_conversation("conv_resume_me")
    # No recording yet → fresh launch (--session-id).
    assert qwen_session_recording_exists(sid, ws_a) is False
    # qwen records under the LAUNCH workspace's project slug.
    chats = tmp_path / ".qwen" / "projects" / _qwen_project_slug(ws_a) / "chats"
    chats.mkdir(parents=True)
    (chats / f"{sid}.jsonl").write_text("{}\n", encoding="utf-8")
    assert qwen_session_recording_exists(sid, ws_a) is True
    # Resuming the SAME conversation from a DIFFERENT workspace must NOT see it:
    # qwen --resume is per-project, so a cross-workspace True would pick --resume
    # and land on qwen's blocking "No saved session found" screen.
    assert qwen_session_recording_exists(sid, ws_b) is False
    # A different conversation's id under the same workspace is unaffected.
    assert qwen_session_recording_exists(qwen_session_id_for_conversation("conv_x"), ws_a) is False


def test_qwen_session_recording_path_is_workspace_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.qwen_native.bridge import (
        _qwen_project_slug,
        qwen_session_recording_path,
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    ws = tmp_path / "repo"
    ws.mkdir()
    sid = qwen_session_id_for_conversation("conv_rec")
    expected = tmp_path / ".qwen" / "projects" / _qwen_project_slug(ws) / "chats" / f"{sid}.jsonl"
    assert qwen_session_recording_path(sid, ws) == expected


def test_bridge_submit_and_confirmation_append_jsonl(tmp_path: Path) -> None:
    bridge = tmp_path / "bridge"
    prepare_bridge_files(bridge)
    in_file = input_file_path(bridge)
    assert in_file.exists() and in_file.read_text() == ""

    submit_user_message(bridge, content="hello world")
    submit_confirmation(bridge, request_id="r1", allowed=True)

    lines = [json.loads(line) for line in in_file.read_text().splitlines() if line.strip()]
    assert lines[0] == {"type": "submit", "text": "hello world"}
    assert lines[1] == {"type": "confirmation_response", "request_id": "r1", "allowed": True}


def test_forward_state_roundtrip_and_clear(tmp_path: Path) -> None:
    state = _ForwardState(
        offset=123,
        seen_uuids=["a", "b"],
        last_assistant_text="buffered answer",
        last_assistant_stop_reason="tool_use",
    )
    assert _write_state(tmp_path, state) is True
    loaded = _read_state(tmp_path)
    assert loaded.offset == 123
    assert loaded.seen_uuids == ["a", "b"]
    assert loaded.last_assistant_text == "buffered answer"
    assert loaded.last_assistant_stop_reason == "tool_use"
    # Clearing resets the cursor so a re-created terminal starts clean.
    clear_qwen_bridge_state(tmp_path)
    cleared = _read_state(tmp_path)
    assert cleared.offset == 0
    assert cleared.seen_uuids == []


def test_forward_state_caps_seen_uuids(tmp_path: Path) -> None:
    # The dedup window is bounded so the state file can't grow unbounded.
    state = _ForwardState(offset=1, seen_uuids=[str(i) for i in range(1000)])
    assert _write_state(tmp_path, state) is True
    loaded = _read_state(tmp_path)
    assert len(loaded.seen_uuids or []) == 512
    assert (loaded.seen_uuids or [])[-1] == "999"  # most-recent retained


def test_seen_dedup_window_keeps_most_recent_in_insertion_order(tmp_path: Path) -> None:
    """The persisted dedup window retains the *most recent* uuids, in order.

    Regression: ``seen`` used to be a ``set``, so the forwarder's
    ``list(seen)`` at persist time was hash-ordered and ``_write_state``'s
    ``[-_DEDUP_WINDOW:]`` cap kept an arbitrary subset — not the most recent.
    On a qwen relaunch past ``_DEDUP_WINDOW`` events (offset rewinds to 0 and
    the file is re-read from the top), recent uuids evicted from the window
    were re-posted as duplicate bubbles. Building ``seen`` through
    :func:`_new_seen` (an insertion-ordered ``dict``) keeps the real tail.

    This exercises the forwarder's own reload/persist path — ``_new_seen`` (the
    line-301 ``seen = _new_seen(persisted.seen_uuids)`` idiom) then
    ``list(seen)`` — so a revert to a ``set`` fails the ordering assertion here
    (unlike ``test_forward_state_caps_seen_uuids``, which feeds an
    already-ordered list straight into ``_write_state`` and so never sees the
    ordering bug).
    """
    uuids = [f"u{i:05d}" for i in range(_DEDUP_WINDOW * 2)]
    seen = _new_seen(uuids)

    assert _write_state(tmp_path, _ForwardState(offset=7, seen_uuids=list(seen))) is True

    kept = _read_state(tmp_path).seen_uuids or []
    # The cap must keep the most-recent _DEDUP_WINDOW uuids, in order — not an
    # arbitrary hash-ordered subset (which a set-backed ``seen`` produced).
    assert kept == uuids[-_DEDUP_WINDOW:]


def test_tmux_target_round_trip(tmp_path: Path) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/qwen.sock"), tmux_target="sess:0.0")
    info = read_tmux_info(tmp_path)
    assert info == {"socket_path": "/tmp/qwen.sock", "tmux_target": "sess:0.0"}


def test_read_tmux_info_missing(tmp_path: Path) -> None:
    assert read_tmux_info(tmp_path) is None


def test_spawn_env_carries_bridge_dir() -> None:
    env = build_qwen_native_spawn_env("conv_spawn_env")
    assert env[BRIDGE_DIR_ENV_VAR] == str(bridge_dir_for_session_id("conv_spawn_env"))


def test_harness_registered_aliased_and_native() -> None:
    from omnigent.harness_aliases import canonicalize_harness, is_native_harness
    from omnigent.native.native_coding_agents import native_coding_agent_for_harness
    from omnigent.runtime.harnesses import _HARNESS_MODULES
    from omnigent.spec._omnigent_compat import OMNIGENT_HARNESSES

    # Registry entry resolves to the harness module.
    assert _HARNESS_MODULES["qwen-native"] == "omnigent.inner.qwen_native_harness"
    # Allowlisted + recognized as a native-terminal harness (both spellings).
    assert "qwen-native" in OMNIGENT_HARNESSES
    assert is_native_harness("qwen-native") is True
    assert is_native_harness("native-qwen") is True
    assert canonicalize_harness("native-qwen") == "qwen-native"
    # Native coding-agent metadata is wired for the picker / labels.
    agent = native_coding_agent_for_harness("qwen-native")
    assert agent is not None
    assert agent.terminal_name == "qwen"
    assert agent.display_name == "Qwen Code"
    assert agent.agent_name == "qwen-native-ui"


def test_harness_create_app_builds() -> None:
    from omnigent.inner.qwen_native_harness import create_app

    app = create_app()
    assert app is not None


# --- bridge tmux helpers (interrupt / hard-stop) -----------------------------


class _FakeProc:
    """Minimal ``subprocess.run`` result stand-in."""

    def __init__(self, returncode: int = 0, stderr: str = "", stdout: str = "") -> None:
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


def test_inject_interrupt_sends_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/q.sock"), tmux_target="sess:0.0")
    captured: list[list[str]] = []
    monkeypatch.setattr(
        qnb.subprocess, "run", lambda cmd, **_k: captured.append(cmd) or _FakeProc(0)
    )
    qnb.inject_interrupt(tmp_path, timeout_s=1.0)
    # No ``-l`` flag: tmux interprets ``Escape`` as a key name, not literal text.
    assert captured[0] == ["tmux", "-S", "/tmp/q.sock", "send-keys", "-t", "sess:0.0", "Escape"]


def test_kill_session_kills_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_tmux_target(tmp_path, socket_path=Path("/tmp/q.sock"), tmux_target="sess:0.0")
    captured: list[list[str]] = []
    monkeypatch.setattr(
        qnb.subprocess, "run", lambda cmd, **_k: captured.append(cmd) or _FakeProc(0)
    )
    qnb.kill_session(tmp_path, timeout_s=1.0)
    assert captured[0] == ["tmux", "-S", "/tmp/q.sock", "kill-session", "-t", "sess:0.0"]


def test_run_tmux_raises_on_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qnb.subprocess, "run", lambda *_a, **_k: _FakeProc(1, stderr="boom"))
    with pytest.raises(RuntimeError, match="boom"):
        qnb._run_tmux("/tmp/q.sock", "send-keys")


def test_inject_interrupt_raises_when_target_unadvertised(tmp_path: Path) -> None:
    # No tmux.json written → the wait times out fast and raises.
    with pytest.raises(RuntimeError):
        qnb.inject_interrupt(tmp_path, timeout_s=0.05)


# --- forwarder: post + poll loop + supervisor --------------------------------


class _RecordingClient:
    """Async httpx-client stub that records POSTs and returns HTTP 200."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []

    async def post(self, url: str, *, json: dict) -> httpx.Response:
        self.posts.append((url, json))
        return httpx.Response(200, request=httpx.Request("POST", url))


async def test_post_conversation_item_shape() -> None:
    client = _RecordingClient()
    item = fwd._MirrorItem(
        uuid="u1",
        item_type="message",
        item_data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        response_id="qwen:u1",
    )
    await fwd._post_conversation_item(client, session_id="conv_1", item=item)  # type: ignore[arg-type]
    url, body = client.posts[0]
    assert url == "/v1/sessions/conv_1/events"
    assert body["type"] == "external_conversation_item"
    assert body["data"] == {
        "item_type": "message",
        "item_data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        "response_id": "qwen:u1",
        "source_id": "qwen:u1",
    }


async def test_post_external_session_status_shape() -> None:
    client = _RecordingClient()
    terminal = fwd._TerminalStatus(
        uuid="r1", status="idle", output="answer", response_id="qwen:r1"
    )

    await fwd._post_external_session_status(  # type: ignore[arg-type]
        client, session_id="conv_1", terminal=terminal
    )

    _, body = client.posts[0]
    assert body == {
        "type": "external_session_status",
        "data": {
            "status": "idle",
            "response_id": "qwen:r1",
            "output": "answer",
            "turn_completed": True,
        },
    }


async def test_thinking_only_turn_end_confirms_an_empty_output(tmp_path: Path) -> None:
    """A turn that ends on thinking alone is confirmed with empty output, not an earlier line."""
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_asst_ev("a1", [{"type": "text", "text": "Now hook it into X:"}]))
        + _ev_bytes(
            _asst_ev("a2", [{"type": "tool_use", "id": "t1", "name": "shell"}], "tool_use")
        )
        + _ev_bytes(_message_stop_ev("stop-tool"))
        + _ev_bytes(_asst_ev("a3", [{"type": "thinking", "thinking": "Wait for the gate."}]))
        + _ev_bytes(_message_stop_ev("stop-final"))
    )
    actions, _, _, _ = _read_new_forward_events(events, 0, set(), _AGENT, "")
    client = _RecordingClient()

    await fwd._post_external_session_status(  # type: ignore[arg-type]
        client, session_id="conv_1", terminal=actions[-1]
    )

    assert _status_bodies(client) == [
        {
            "status": "idle",
            "response_id": "qwen:stop-final",
            "output": "",
            "turn_completed": True,
        }
    ]


async def test_partial_batch_failure_retries_only_terminal_with_buffered_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = tmp_path / "out.ndjson"
    events.write_bytes(
        _ev_bytes(_asst_ev("a1", [{"type": "text", "text": "durable answer"}]))
        + _ev_bytes(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "uuid": "r1",
            }
        )
    )
    state = _ForwardState(offset=0, seen_uuids=[], last_assistant_text="")
    item_posts: list[str] = []
    terminal_posts: list[str | None] = []

    async def _post_item(_client: object, *, session_id: str, item: object) -> None:
        item_posts.append(item.uuid)  # type: ignore[attr-defined]

    async def _post_terminal(
        _client: object,
        *,
        session_id: str,
        terminal: object,
        interrupted: bool = False,
        background_task_count: int | None = None,
    ) -> None:
        if not terminal_posts:
            terminal_posts.append(None)
            raise httpx.ConnectError("terminal unavailable")
        terminal_posts.append(terminal.output)  # type: ignore[attr-defined]

    monkeypatch.setattr(fwd, "_post_conversation_item", _post_item)
    monkeypatch.setattr(fwd, "_post_external_session_status", _post_terminal)
    actions, _, _, _ = _read_new_forward_events(events, 0, set(), _AGENT, "")

    with pytest.raises(httpx.ConnectError, match="terminal unavailable"):
        await fwd._deliver_forward_actions(  # type: ignore[arg-type]
            object(), session_id="conv", bridge_dir=tmp_path, state=state, actions=actions
        )

    persisted = _read_state(tmp_path)
    assert persisted.offset == 0
    assert persisted.seen_uuids == ["a1"]
    assert persisted.last_assistant_text == "durable answer"
    retry_actions, retry_offset, _, _ = _read_new_forward_events(
        events,
        persisted.offset,
        set(persisted.seen_uuids or []),
        _AGENT,
        persisted.last_assistant_text,
        persisted.last_assistant_stop_reason,
    )
    assert [action.uuid for action in retry_actions] == ["r1"]

    await fwd._deliver_forward_actions(  # type: ignore[arg-type]
        object(),
        session_id="conv",
        bridge_dir=tmp_path,
        state=persisted,
        actions=retry_actions,
    )
    persisted.offset = retry_offset
    assert _write_state(tmp_path, persisted) is True

    assert item_posts == ["a1"]
    assert terminal_posts == [None, "durable answer"]
    final = _read_state(tmp_path)
    assert final.seen_uuids == ["a1", "r1"]
    assert final.last_assistant_text == ""


async def test_forward_loop_posts_new_events_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    events_file_path(bridge).write_bytes(_ev_bytes(_user_ev("u1", "hello")))

    posted: list[str] = []

    async def _fake_post(_client: object, *, session_id: str, item: object) -> None:
        posted.append(item.response_id)  # type: ignore[attr-defined]

    monkeypatch.setattr(fwd, "_post_conversation_item", _fake_post)

    task = asyncio.create_task(
        fwd.forward_qwen_events_to_session(
            base_url="http://test",
            headers={},
            session_id="conv",
            bridge_dir=bridge,
            agent_name=_AGENT,
            poll_interval_s=0.01,
        )
    )
    for _ in range(200):
        if posted:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    # Awaiting the cancelled task must propagate CancelledError (clean teardown).
    with pytest.raises(asyncio.CancelledError):
        _ = await task

    assert posted == ["qwen:u1"]
    # Offset + dedup set are persisted so a restart resumes without re-posting.
    state = _read_state(bridge)
    assert state.offset > 0
    assert "u1" in (state.seen_uuids or [])


async def test_compaction_mirror_seeds_at_eof_and_posts_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = tmp_path / "chat.jsonl"
    # A pre-existing compression record (resume case): must NOT be re-posted.
    rec.write_bytes(_ev_bytes(_compression_record(1)))

    posted: list[str] = []

    async def _fake_post(_client: object, *, session_id: str, status: str) -> None:
        posted.append(status)

    monkeypatch.setattr(fwd, "_post_external_compaction_status", _fake_post)

    task = asyncio.create_task(
        fwd.supervise_qwen_compaction_mirror(
            base_url="http://test",
            headers={},
            session_id="conv",
            recording_path=rec,
            poll_interval_s=0.01,
        )
    )
    # Let it seed at EOF; the pre-existing record stays unposted.
    await asyncio.sleep(0.05)
    assert posted == []
    # A new compression now lands and is mirrored.
    with open(rec, "ab") as fh:
        fh.write(_ev_bytes(_compression_record(1)))
    for _ in range(200):
        if posted:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await task
    assert posted == ["completed"]


async def test_supervise_restarts_then_propagates_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}
    sleeps: list[float] = []

    async def _fake_forward(**_kw: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")  # first run crashes → supervisor restarts
        raise asyncio.CancelledError()  # second run cancelled → propagates out

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(fwd, "forward_qwen_events_to_session", _fake_forward)
    monkeypatch.setattr(fwd, "_supervisor_sleep", _fake_sleep)
    # Never "healthy" (uptime 0) so the backoff is not reset between runs.
    monkeypatch.setattr(fwd, "_supervisor_monotonic", lambda: 0.0)

    with pytest.raises(asyncio.CancelledError):
        await fwd.supervise_qwen_forwarder(
            base_url="http://test",
            headers={},
            session_id="conv",
            bridge_dir=tmp_path,
            agent_name=_AGENT,
        )

    assert calls["n"] == 2
    assert sleeps == [1.0]  # initial backoff before the one restart


# --- Stop marks, turn-end confirmation and background shells ----------------


def _turn_bytes(name: str) -> bytes:
    """One finished Qwen turn: a prose answer, then its message_stop turn end."""
    return _ev_bytes(_asst_ev(f"{name}-text", [{"type": "text", "text": name}])) + _ev_bytes(
        _message_stop_ev(f"{name}-end")
    )


def _tool_result_ev(uuid: str, tool_use_id: str, content: str) -> dict:
    """A user record carrying one tool_result block, as Qwen writes a tool's output."""
    return {
        "type": "user",
        "uuid": uuid,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": content}],
        },
    }


def _shell_call_bytes(tool_id: str, tool_name: str = "run_shell_command") -> bytes:
    """An assistant tool_use record that asks for one tool to run."""
    call = {"type": "tool_use", "id": tool_id, "name": tool_name}
    return _ev_bytes(_asst_ev(f"{tool_id}-call", [call], stop_reason="tool_use"))


def _shell_result_bytes(tool_id: str, shell_id: str) -> bytes:
    """The tool_result announcing a background shell, as Qwen writes it."""
    content = f"Background shell {shell_id} started (pid 123)."
    return _ev_bytes(_tool_result_ev(f"{tool_id}-result", tool_id, content))


def _notification_bytes(
    uuid: str, shell_id: str, *, kind: str = "shell", status: str = "completed"
) -> bytes:
    """A Qwen task-notification user record that reports one background task."""
    text = (
        f"<task-notification>\n<task-id>{shell_id}</task-id>\n<kind>{kind}</kind>\n"
        f"<status>{status}</status>\n</task-notification>"
    )
    return _ev_bytes(_user_ev(uuid, text))


def _status_bodies(client: _RecordingClient) -> list[dict]:
    """The ``data`` of every external_session_status POST, in order."""
    return [body["data"] for _, body in client.posts if body["type"] == "external_session_status"]


def _append(path: Path, data: bytes) -> None:
    """Append bytes to an events file, as Qwen does while a session runs."""
    with path.open("ab") as fh:
        fh.write(data)


async def _poll_forwarder(
    client: _RecordingClient, bridge_dir: Path, state: fwd._ForwardState
) -> None:
    """Run one real forwarder poll over the bridge dir's events file."""
    await fwd._forward_new_events(
        client,  # type: ignore[arg-type]
        session_id="conv",
        bridge_dir=bridge_dir,
        events_file=events_file_path(bridge_dir),
        agent_name=_AGENT,
        state=state,
    )


class _FailingFirstPostClient(_RecordingClient):
    """Fails one POST of an event type (the first, or the one after *skip* of them) once."""

    def __init__(self, event_type: str, *, skip: int = 0) -> None:
        super().__init__()
        self._event_type = event_type
        self._skip = skip
        self._seen = 0
        self._failed = False

    async def post(self, url: str, *, json: dict) -> httpx.Response:
        if json["type"] == self._event_type and not self._failed:
            if self._seen == self._skip:
                self._failed = True
                raise httpx.ConnectError("server unavailable")
            self._seen += 1
        return await super().post(url, json=json)


async def test_backlogged_turn_ends_each_keep_the_stop_sent_during_their_own_turn(
    tmp_path: Path,
) -> None:
    """Turns B and C are stopped while A's end is still unread: only B and C are unconfirmed."""
    events = events_file_path(tmp_path)
    events.write_bytes(_turn_bytes("a"))
    qnb.mark_turn_interrupted(tmp_path)  # Stop during B
    _append(events, _turn_bytes("b"))
    qnb.mark_turn_interrupted(tmp_path)  # Stop during C
    _append(events, _turn_bytes("c"))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])

    await _poll_forwarder(client, tmp_path, state)

    confirmed = [status.get("turn_completed") is True for status in _status_bodies(client)]
    assert confirmed == [True, False, False]
    assert state.turn_end_interrupted == {}


async def test_repeated_stops_on_an_idle_session_cost_one_turn_end(tmp_path: Path) -> None:
    """Several Stops with nothing running mark only the next turn end, not the ones after it."""
    events = events_file_path(tmp_path)
    events.write_bytes(_turn_bytes("a"))
    for _ in range(3):
        qnb.mark_turn_interrupted(tmp_path)
    _append(events, _turn_bytes("b"))
    _append(events, _turn_bytes("c"))
    client = _RecordingClient()

    await _poll_forwarder(client, tmp_path, fwd._ForwardState(offset=0, seen_uuids=[]))

    confirmed = [status.get("turn_completed") is True for status in _status_bodies(client)]
    assert confirmed == [True, False, True]


async def test_interrupted_turn_end_is_not_confirmed_but_the_next_one_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn ended by Stop keeps main's unconfirmed shape; the following turn is confirmed."""
    write_tmux_target(tmp_path, socket_path=Path("/tmp/q.sock"), tmux_target="sess:0.0")
    monkeypatch.setattr(qnb.subprocess, "run", lambda *_a, **_k: _FakeProc(0))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])

    def turn_end(uuid: str) -> fwd._TerminalStatus:
        return fwd._TerminalStatus(uuid=uuid, status="idle", output=None, response_id=uuid)

    qnb.inject_interrupt(tmp_path, timeout_s=1.0)
    for uuid in ("stopped", "next"):
        await fwd._deliver_forward_actions(  # type: ignore[arg-type]
            client, session_id="conv_1", bridge_dir=tmp_path, state=state, actions=[turn_end(uuid)]
        )

    stopped, following = _status_bodies(client)
    assert "turn_completed" not in stopped
    assert "output" not in stopped
    assert following["turn_completed"] is True


def test_a_failed_escape_keeps_the_interrupt_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Stop whose Escape fails keeps its mark; a spare mark only unconfirms the next turn."""
    write_tmux_target(tmp_path, socket_path=Path("/tmp/q.sock"), tmux_target="sess:0.0")
    monkeypatch.setattr(qnb.subprocess, "run", lambda *_a, **_k: _FakeProc(1, stderr="gone"))

    with pytest.raises(RuntimeError):
        qnb.inject_interrupt(tmp_path, timeout_s=1.0)

    assert qnb.take_turn_interrupted(tmp_path, record_offset=0) is True


def test_a_failed_escape_never_erases_a_concurrent_successful_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop A's Escape fails after Stop B's Escape got through; B's mark must stand."""
    write_tmux_target(tmp_path, socket_path=Path("/tmp/q.sock"), tmux_target="sess:0.0")
    calls: list[int] = []

    def _run(*_a: object, **_k: object) -> _FakeProc:
        calls.append(len(calls))
        if len(calls) == 1:
            qnb.inject_interrupt(tmp_path, timeout_s=1.0)  # Stop B, while A's send is in flight
            return _FakeProc(1, stderr="pane gone")
        return _FakeProc(0)

    monkeypatch.setattr(qnb.subprocess, "run", _run)

    with pytest.raises(RuntimeError):
        qnb.inject_interrupt(tmp_path, timeout_s=1.0)

    assert qnb.take_turn_interrupted(tmp_path, record_offset=0) is True


def test_concurrent_stop_marks_and_takes_never_raise_or_tear(tmp_path: Path) -> None:
    """Stops marked on one thread while another takes them never raise or leave a torn set."""
    events = events_file_path(tmp_path)
    events.write_bytes(b"")
    errors: list[BaseException] = []

    def mark_stops() -> None:
        try:
            for _ in range(400):
                _append(events, b"x")  # each mark lands at a distinct events-file size
                qnb.mark_turn_interrupted(tmp_path)
        except BaseException as exc:
            errors.append(exc)

    def take_stops() -> None:
        try:
            for _ in range(400):
                qnb.take_turn_interrupted(tmp_path, record_offset=events.stat().st_size)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=mark_stops), threading.Thread(target=take_stops)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    leftover = set(qnb._INTERRUPTED_TURNS.get(str(tmp_path), set()))
    assert leftover <= set(range(1, 401))
    assert qnb.take_turn_interrupted(tmp_path, record_offset=400) is bool(leftover)
    assert qnb.take_turn_interrupted(tmp_path, record_offset=400) is False


async def test_retried_turn_end_reuses_its_interrupt_decision_and_clears_it_on_success(
    tmp_path: Path,
) -> None:
    """A retry keeps the Stop decision from its first attempt; success drops the entry."""
    client = _FailingFirstPostClient("external_session_status")
    state = fwd._ForwardState(offset=0, seen_uuids=[])
    qnb.mark_turn_interrupted(tmp_path)  # a Stop during the turn whose POST will be retried
    turn_end = fwd._TerminalStatus(uuid="t1", status="idle", output=None, response_id="qwen:t1")

    with pytest.raises(httpx.ConnectError):
        await fwd._deliver_forward_actions(  # type: ignore[arg-type]
            client, session_id="conv_1", bridge_dir=tmp_path, state=state, actions=[turn_end]
        )
    assert _read_state(tmp_path).turn_end_interrupted == {"t1": True}
    qnb.mark_turn_interrupted(tmp_path)  # a Stop during the next turn must not reach the retry

    await fwd._deliver_forward_actions(  # type: ignore[arg-type]
        client, session_id="conv_1", bridge_dir=tmp_path, state=state, actions=[turn_end]
    )

    assert "turn_completed" not in _status_bodies(client)[0]
    assert state.turn_end_interrupted == {}
    assert qnb.take_turn_interrupted(tmp_path, record_offset=0) is True


async def test_restart_drops_in_memory_stop_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restarted forwarder has no pending Stops, so the next turn end is confirmed."""
    qnb.mark_turn_interrupted(tmp_path)
    monkeypatch.setattr(qnb, "_INTERRUPTED_TURNS", {})  # a fresh process starts with no marks
    client = _RecordingClient()
    turn_end = fwd._TerminalStatus(uuid="t1", status="idle", output="", response_id="qwen:t1")

    await fwd._deliver_forward_actions(  # type: ignore[arg-type]
        client,
        session_id="conv_1",
        bridge_dir=tmp_path,
        state=fwd._ForwardState(offset=0, seen_uuids=[]),
        actions=[turn_end],
    )

    assert _status_bodies(client)[0]["turn_completed"] is True


async def test_a_hard_stop_after_escape_keeps_the_stopped_turn_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Escape then a hard stop: the stopped turn end, read late, is not confirmed."""
    write_tmux_target(tmp_path, socket_path=Path("/tmp/q.sock"), tmux_target="sess:0.0")
    monkeypatch.setattr(qnb.subprocess, "run", lambda *_a, **_k: _FakeProc(0))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])

    qnb.inject_interrupt(tmp_path, timeout_s=1.0)
    qnb.kill_session(tmp_path, timeout_s=1.0)
    await fwd._deliver_forward_actions(  # type: ignore[arg-type]
        client,
        session_id="conv_1",
        bridge_dir=tmp_path,
        state=state,
        actions=[fwd._TerminalStatus(uuid="stopped", status="idle", output=None, response_id="s")],
    )

    (stopped,) = _status_bodies(client)
    assert "turn_completed" not in stopped


def test_clearing_forward_state_drops_pending_stop_marks(tmp_path: Path) -> None:
    """Clearing the forwarder state for a re-created terminal forgets its pending Stops."""
    qnb.mark_turn_interrupted(tmp_path)

    fwd.clear_qwen_bridge_state(tmp_path)

    assert qnb.take_turn_interrupted(tmp_path, record_offset=0) is False


def test_old_forward_state_file_loads_without_turn_decisions(tmp_path: Path) -> None:
    """A state file written before decisions and shells existed loads with empty defaults."""
    legacy = {"offset": 42, "seen_uuids": ["a"], "last_assistant_text": "x"}
    (tmp_path / fwd._STATE_FILE).write_text(json.dumps(legacy), encoding="utf-8")

    loaded = _read_state(tmp_path)

    assert loaded.offset == 42
    assert loaded.turn_end_interrupted == {}
    assert loaded.background_shells == fwd._BackgroundShells()
    assert loaded.background_reported_count == 0


def test_forward_state_persists_decisions_shells_and_reported_count(tmp_path: Path) -> None:
    """Pending Stop decisions, running shells and the last reported count survive a restart."""
    shells = fwd._BackgroundShells(
        running_ids=["bg_1a2b3c4d"], tool_use_names={"call-1": "run_shell_command"}
    )
    state = fwd._ForwardState(
        offset=5,
        seen_uuids=["a"],
        turn_end_interrupted={"t1": True},
        background_shells=shells,
        background_reported_count=1,
    )
    assert _write_state(tmp_path, state) is True

    loaded = _read_state(tmp_path)

    assert loaded.turn_end_interrupted == {"t1": True}
    assert loaded.background_shells == shells
    assert loaded.background_reported_count == 1


async def test_failed_turn_end_keeps_its_error_and_is_never_confirmed(tmp_path: Path) -> None:
    """A failed edge sends its error output and never carries turn_completed."""
    client = _RecordingClient()
    failed = fwd._TerminalStatus(
        uuid="f1", status="failed", output="tool failed", response_id="qwen:f1"
    )

    await fwd._post_external_session_status(  # type: ignore[arg-type]
        client, session_id="conv_1", terminal=failed
    )

    assert _status_bodies(client) == [
        {"status": "failed", "response_id": "qwen:f1", "output": "tool failed"}
    ]


async def test_session_without_background_shells_sends_no_background_count(tmp_path: Path) -> None:
    """A session that never ran a shell adds no background_task_count to its idle edges."""
    events_file_path(tmp_path).write_bytes(_turn_bytes("a") + _turn_bytes("b"))
    client = _RecordingClient()

    await _poll_forwarder(client, tmp_path, fwd._ForwardState(offset=0, seen_uuids=[]))

    statuses = _status_bodies(client)
    assert len(statuses) == 2
    assert all("background_task_count" not in status for status in statuses)


async def test_background_count_reports_one_then_zero_once_then_omits(tmp_path: Path) -> None:
    """A shell's idle edge reports 1, its finish reports 0 once, and later idle edges omit it."""
    events = events_file_path(tmp_path)
    events.write_bytes(_shell_call_bytes("call-1") + _shell_result_bytes("call-1", "bg_1a2b3c4d"))
    _append(events, _turn_bytes("a"))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])
    await _poll_forwarder(client, tmp_path, state)

    _append(events, _notification_bytes("n-1", "bg_1a2b3c4d") + _turn_bytes("b"))
    await _poll_forwarder(client, tmp_path, state)
    _append(events, _turn_bytes("c"))
    await _poll_forwarder(client, tmp_path, state)

    counts = [status.get("background_task_count", "omitted") for status in _status_bodies(client)]
    assert counts == [1, 0, "omitted"]


async def test_non_shell_tool_printing_the_start_marker_is_not_counted(tmp_path: Path) -> None:
    """Only run_shell_command results count, so another tool echoing the marker adds nothing."""
    events = events_file_path(tmp_path)
    events.write_bytes(_shell_call_bytes("call-1") + _shell_result_bytes("call-1", "bg_1a2b3c4d"))
    _append(events, _turn_bytes("a"))
    _append(events, _shell_call_bytes("call-2", tool_name="read_file"))
    _append(events, _shell_result_bytes("call-2", "bg_deadbeef") + _turn_bytes("b"))
    client = _RecordingClient()

    await _poll_forwarder(client, tmp_path, fwd._ForwardState(offset=0, seen_uuids=[]))

    counts = [status.get("background_task_count") for status in _status_bodies(client)]
    assert counts == [1, 1]


async def test_malformed_task_notifications_leave_the_shell_running(tmp_path: Path) -> None:
    """Notifications with a non-shell kind, non-final status or no close tag keep it running."""
    events = events_file_path(tmp_path)
    events.write_bytes(_shell_call_bytes("call-1") + _shell_result_bytes("call-1", "bg_1a2b3c4d"))
    _append(events, _turn_bytes("a"))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])
    await _poll_forwarder(client, tmp_path, state)

    _append(events, _notification_bytes("n-1", "bg_1a2b3c4d", status="running"))
    _append(events, _notification_bytes("n-2", "bg_1a2b3c4d", kind="agent"))
    truncated = "<task-notification><task-id>bg_1a2b3c4d</task-id><kind>shell</kind>"
    _append(events, _ev_bytes(_user_ev("n-3", truncated + "<status>completed</status>")))
    _append(events, _turn_bytes("b"))
    await _poll_forwarder(client, tmp_path, state)

    counts = [status.get("background_task_count") for status in _status_bodies(client)]
    assert counts == [1, 1]


async def test_a_shell_past_the_id_cap_keeps_the_count_above_zero(tmp_path: Path) -> None:
    """With 33 shells started, finishing the first 32 must not report 0 while the 33rd runs."""
    events = events_file_path(tmp_path)
    starts = b"".join(
        _shell_call_bytes(f"call-{index}")
        + _shell_result_bytes(f"call-{index}", f"bg_{index:08x}")
        for index in range(33)
    )
    events.write_bytes(starts + _turn_bytes("a"))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])
    await _poll_forwarder(client, tmp_path, state)

    # Reload from disk, so the untracked shell must survive the persisted state too.
    state = fwd._read_state(tmp_path)
    finishes = b"".join(_notification_bytes(f"note-{i}", f"bg_{i:08x}") for i in range(32))
    _append(events, finishes + _turn_bytes("b"))
    await _poll_forwarder(client, tmp_path, state)
    _append(events, _notification_bytes("note-32", "bg_00000020") + _turn_bytes("c"))
    await _poll_forwarder(client, tmp_path, state)

    counts = [status.get("background_task_count") for status in _status_bodies(client)]
    assert counts == [33, 1, 0]


async def test_a_retried_batch_does_not_double_count_shells_past_the_id_cap(
    tmp_path: Path,
) -> None:
    """Re-reading a batch after a failed POST counts the shells past the cap only once."""
    starts = b"".join(
        _shell_call_bytes(f"call-{index}")
        + _shell_result_bytes(f"call-{index}", f"bg_{index:08x}")
        for index in range(34)
    )
    events_file_path(tmp_path).write_bytes(starts + _turn_bytes("a"))
    client = _FailingFirstPostClient("external_session_status")
    state = fwd._ForwardState(offset=0, seen_uuids=[])

    with pytest.raises(httpx.ConnectError):
        await _poll_forwarder(client, tmp_path, state)
    await _poll_forwarder(client, tmp_path, state)

    assert [status.get("background_task_count") for status in _status_bodies(client)] == [34]
    assert fwd._read_state(tmp_path).background_shells.untracked == 2


async def test_truncating_the_event_file_resets_the_running_shell_count(tmp_path: Path) -> None:
    """A truncated event file is a new Qwen process, so its old shell count is dropped."""
    events = events_file_path(tmp_path)
    events.write_bytes(_shell_call_bytes("call-1") + _shell_result_bytes("call-1", "bg_1a2b3c4d"))
    _append(events, _turn_bytes("a"))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])
    await _poll_forwarder(client, tmp_path, state)

    events.write_bytes(_turn_bytes("fresh"))
    assert events.stat().st_size < state.offset
    await _poll_forwarder(client, tmp_path, state)

    counts = [status.get("background_task_count") for status in _status_bodies(client)]
    assert counts == [1, 0]


async def test_shell_start_counts_when_its_tool_call_was_read_in_an_earlier_poll(
    tmp_path: Path,
) -> None:
    """The tool-name map survives a poll boundary, so a start whose call came earlier counts."""
    events = events_file_path(tmp_path)
    events.write_bytes(_shell_call_bytes("call-1"))
    client = _RecordingClient()
    state = fwd._ForwardState(offset=0, seen_uuids=[])
    await _poll_forwarder(client, tmp_path, state)

    _append(events, _shell_result_bytes("call-1", "bg_1a2b3c4d") + _turn_bytes("a"))
    await _poll_forwarder(client, tmp_path, state)

    assert _status_bodies(client)[0]["background_task_count"] == 1


async def test_a_retried_turn_end_keeps_the_answer_it_already_mirrored(tmp_path: Path) -> None:
    """A failed turn-end POST re-reads the batch; the delivered answer must still be its output."""
    tool_only = _asst_ev("tool", [{"type": "tool_use", "id": "t1", "name": "x"}], "tool_use")
    events_file_path(tmp_path).write_bytes(
        _ev_bytes(tool_only)
        + _ev_bytes(_message_stop_ev("tool-stop"))
        + _ev_bytes(_tool_result_ev("tool-result", "t1", "ok"))
        + _turn_bytes("final answer")
    )
    client = _FailingFirstPostClient("external_session_status")
    state = fwd._ForwardState(offset=0, seen_uuids=[])

    with pytest.raises(httpx.ConnectError):
        await _poll_forwarder(client, tmp_path, state)
    await _poll_forwarder(client, tmp_path, state)

    (turn_end,) = _status_bodies(client)
    assert turn_end["output"] == "final answer"
    assert turn_end["turn_completed"] is True


async def test_a_failed_drop_to_zero_report_is_retried_as_zero(tmp_path: Path) -> None:
    """When the shell's finish report fails, the retry still sends 0 rather than omitting it."""
    events = events_file_path(tmp_path)
    events.write_bytes(
        _shell_call_bytes("call-1")
        + _shell_result_bytes("call-1", "bg_1a2b3c4d")
        + _turn_bytes("a")
    )
    state = fwd._ForwardState(offset=0, seen_uuids=[])
    await _poll_forwarder(_RecordingClient(), tmp_path, state)
    _append(events, _notification_bytes("note-1", "bg_1a2b3c4d") + _turn_bytes("b"))
    client = _FailingFirstPostClient("external_session_status")

    with pytest.raises(httpx.ConnectError):
        await _poll_forwarder(client, tmp_path, state)
    await _poll_forwarder(client, tmp_path, state)

    assert [status.get("background_task_count") for status in _status_bodies(client)] == [0]


def test_stop_marks_and_takes_from_two_threads_need_the_lock(tmp_path: Path) -> None:
    """A take scanning a large Stop set while another thread adds must not see it change size."""
    events = events_file_path(tmp_path)
    events.write_bytes(b"")
    with qnb._INTERRUPTED_TURNS_LOCK:
        qnb._INTERRUPTED_TURNS[str(tmp_path)] = set(range(1_000_000, 1_020_000))
    errors: list[BaseException] = []
    done = threading.Event()

    def add_stops() -> None:
        try:
            for _ in range(300):
                with events.open("ab") as fh:
                    fh.write(b"x")
                qnb.mark_turn_interrupted(tmp_path)
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        adder = threading.Thread(target=add_stops)
        adder.start()
        while not done.is_set():
            try:
                qnb.take_turn_interrupted(tmp_path, record_offset=-1)
            except BaseException as exc:
                errors.append(exc)
                break
        adder.join()
    finally:
        sys.setswitchinterval(previous)
        qnb.clear_turn_interrupted(tmp_path)

    assert errors == []


def test_a_relaunch_survives_a_state_file_that_is_not_an_object(tmp_path: Path) -> None:
    """A state file holding a JSON list or number must not block the bridge reset."""
    (tmp_path / fwd._STATE_FILE).write_text("[1, 2]")

    fwd.clear_qwen_bridge_state(tmp_path)

    assert fwd._read_state(tmp_path).offset == 0


async def test_a_relaunch_clears_a_background_count_the_server_still_shows(tmp_path: Path) -> None:
    """After a relaunch resets the bridge, the first shell-free idle edge sends an explicit 0."""
    events = events_file_path(tmp_path)
    events.write_bytes(
        _shell_call_bytes("call-1")
        + _shell_result_bytes("call-1", "bg_1a2b3c4d")
        + _turn_bytes("a")
    )
    client = _RecordingClient()
    await _poll_forwarder(client, tmp_path, fwd._ForwardState(offset=0, seen_uuids=[]))

    fwd.clear_qwen_bridge_state(tmp_path)
    events.write_bytes(_turn_bytes("b") + _turn_bytes("c"))
    await _poll_forwarder(client, tmp_path, fwd._read_state(tmp_path))

    counts = [status.get("background_task_count") for status in _status_bodies(client)]
    assert counts == [1, 0, None]


async def test_a_replayed_turn_end_still_closes_its_turn(tmp_path: Path) -> None:
    """A delivered message_stop re-read on retry resets the answer for the next edge."""
    events_file_path(tmp_path).write_bytes(
        _turn_bytes("first")
        + _ev_bytes({"type": "result", "uuid": "r1", "result": "", "is_error": False})
    )
    client = _FailingFirstPostClient("external_session_status", skip=1)
    state = fwd._ForwardState(offset=0, seen_uuids=[])

    with pytest.raises(httpx.ConnectError):
        await _poll_forwarder(client, tmp_path, state)
    await _poll_forwarder(client, tmp_path, state)

    first, second = _status_bodies(client)
    assert first["output"] == "first"
    assert second["output"] == ""


async def test_failed_idle_post_retries_with_the_same_background_count(tmp_path: Path) -> None:
    """A retried idle edge reports the same count, and the shell is counted only once."""
    events_file_path(tmp_path).write_bytes(
        _shell_call_bytes("call-1")
        + _shell_result_bytes("call-1", "bg_1a2b3c4d")
        + _turn_bytes("a")
    )
    client = _FailingFirstPostClient("external_session_status")
    state = fwd._ForwardState(offset=0, seen_uuids=[])

    with pytest.raises(httpx.ConnectError):
        await _poll_forwarder(client, tmp_path, state)
    await _poll_forwarder(client, tmp_path, state)

    counts = [status.get("background_task_count") for status in _status_bodies(client)]
    assert counts == [1]
