"""Unit tests for the genie-native rollout → session forwarder.

Covers the pure mapping layer (:func:`_event_to_item`, :func:`_event_to_terminal`,
:func:`_event_to_compaction`) and the durable-offset reader
(:func:`_read_new_forward_events`) against record shapes captured from a real
``genie`` v0.4.1 codex-format rollout
(``sessions/<Y>/<M>/<D>/rollout-<ts>-<uuid>.jsonl``).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.harnesses.genie_native.forwarder import (
    _CompactionStatus,
    _ForwardState,
    _MirrorItem,
    _read_new_forward_events,
    _read_state,
    _TerminalStatus,
    _write_state,
    clear_genie_bridge_state,
)


def _message(role: str, texts: list[str], msg_id: str, part_type: str | None = None) -> dict:
    ptype = part_type or ("input_text" if role == "user" else "output_text")
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "id": msg_id,
            "content": [{"type": ptype, "text": t} for t in texts],
        },
    }


def _event_msg(msg_type: str, **extra: object) -> dict:
    payload = {"type": msg_type, "turn_id": "turn-1"}
    payload.update(extra)
    return {"type": "event_msg", "payload": payload}


def _write_lines(path: Path, records: list[dict]) -> None:
    path.write_text("".join(json.dumps(e) + "\n" for e in records), encoding="utf-8")


def test_user_message_mirrored(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_message("user", ["fix the bug"], "msg_u1")])
    actions, offset, _ = _read_new_forward_events(rollout, 0, set(), "genie-native-ui", "")
    assert len(actions) == 1
    item = actions[0]
    assert isinstance(item, _MirrorItem)
    assert item.item_data["role"] == "user"
    assert item.item_data["content"] == [{"type": "input_text", "text": "fix the bug"}]
    assert item.response_id == "genie:msg_u1"
    assert offset == rollout.stat().st_size


@pytest.mark.parametrize(
    "context_text",
    [
        "<environment_context>\n  <cwd>/repo</cwd>\n</environment_context>",
        "<databricks_session_context>\nSelected profile: dev\n</databricks_session_context>",
        "<multi_agent_mode>disabled</multi_agent_mode>",
        "  <user_instructions>x</user_instructions>",
    ],
)
def test_injected_context_user_rows_skipped(tmp_path: Path, context_text: str) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(
        rollout,
        [
            _message("user", [context_text], "msg_ctx"),
            _message("developer", ["system prompt"], "msg_dev", part_type="input_text"),
            _message("user", ["real question"], "msg_u2"),
        ],
    )
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert len(actions) == 1
    assert actions[0].item_data["content"][0]["text"] == "real question"


def test_assistant_message_mirrored(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_message("assistant", ["Hi!"], "msg_a1")])
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "genie-native-ui", "")
    item = actions[0]
    assert item.item_data["role"] == "assistant"
    assert item.item_data["agent"] == "genie-native-ui"
    assert item.item_data["content"] == [{"type": "output_text", "text": "Hi!"}]


def test_tool_calls_and_other_records_skipped(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(
        rollout,
        [
            {"type": "session_meta", "payload": {"session_id": "x", "cwd": "/repo"}},
            {
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "id": "t1", "name": "shell"},
            },
            _event_msg("item_completed", item={"type": "UserMessage"}),
            _event_msg("token_count", info={}),
            {"type": "turn_context", "payload": {"turn_id": "turn-1"}},
        ],
    )
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert actions == []


def test_attachment_marker_stripped_from_mirrored_text(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_message("user", ["[Attached: /tmp/x.png]\ndo the thing"], "msg_u1")])
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert actions[0].item_data["content"][0]["text"] == "do the thing"


def test_task_complete_posts_idle_with_last_agent_message(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(
        rollout,
        [
            _message("assistant", ["done."], "msg_a1"),
            _event_msg("task_complete", last_agent_message="done."),
        ],
    )
    actions, _, last = _read_new_forward_events(rollout, 0, set(), "a", "")
    terminal = actions[-1]
    assert isinstance(terminal, _TerminalStatus)
    assert terminal.status == "idle"
    assert terminal.output == "done."
    assert last == ""


def test_task_complete_falls_back_to_buffered_assistant_text(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(
        rollout,
        [
            _message("assistant", ["final answer"], "msg_a1"),
            _event_msg("task_complete"),  # no last_agent_message
        ],
    )
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    terminal = actions[-1]
    assert terminal.status == "idle" and terminal.output == "final answer"


def test_turn_aborted_is_terminal(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_event_msg("turn_aborted")])
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert isinstance(actions[0], _TerminalStatus) and actions[0].status == "idle"


@pytest.mark.parametrize(
    ("msg_type", "expected"),
    [
        ("compaction_started", "in_progress"),
        ("context_compaction_started", "in_progress"),
        ("compacted", "completed"),
        ("compaction_completed", "completed"),
        ("context_compacted", "completed"),
    ],
)
def test_compaction_events(tmp_path: Path, msg_type: str, expected: str) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_event_msg(msg_type)])
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert isinstance(actions[0], _CompactionStatus) and actions[0].status == expected


def test_missing_payload_id_skipped_for_messages(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(
        rollout,
        [
            {"type": "response_item", "payload": {"type": "message", "role": "user"}},
            _message("user", ["hi"], "msg_u1"),
        ],
    )
    actions, _, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert len(actions) == 1 and actions[0].uuid == "msg_u1"


def test_event_msg_rows_dedup_on_line_ordinal(tmp_path: Path) -> None:
    """event_msg rows carry no id — the synthetic line ordinal dedups them."""
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_event_msg("task_complete")])
    actions1, _offset, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert len(actions1) == 1 and actions1[0].uuid == "line:0"
    # Same bytes re-read (e.g. cursor lost): seen-set must suppress the repost.
    actions2, _, _ = _read_new_forward_events(rollout, 0, {"line:0"}, "a", "")
    assert actions2 == []


def test_partial_line_not_consumed_until_newline(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    rollout.write_text(json.dumps(_message("user", ["hi"], "m1"))[:20], encoding="utf-8")
    actions, offset, _ = _read_new_forward_events(rollout, 0, set(), "a", "")
    assert actions == [] and offset == 0


def test_dedup_skips_seen_uuids(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_message("user", ["hi"], "m1")])
    actions, _, _ = _read_new_forward_events(rollout, 0, {"m1"}, "a", "")
    assert actions == []


def test_truncation_rewinds_offset(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-x.jsonl"
    _write_lines(rollout, [_message("user", ["hi"], "m1")])
    big_offset = rollout.stat().st_size + 100
    actions, offset, _ = _read_new_forward_events(rollout, big_offset, set(), "a", "")
    assert len(actions) == 1 and offset == rollout.stat().st_size


def test_missing_file_returns_empty(tmp_path: Path) -> None:
    actions, offset, _ = _read_new_forward_events(tmp_path / "nope.jsonl", 0, set(), "a", "")
    assert actions == [] and offset == 0


def test_state_round_trip_and_clear(tmp_path: Path) -> None:
    assert _write_state(
        tmp_path, _ForwardState(offset=42, seen_uuids=["a", "b"], last_assistant_text="x")
    )
    state = _read_state(tmp_path)
    assert state.offset == 42 and state.seen_uuids == ["a", "b"]
    assert state.last_assistant_text == "x"
    clear_genie_bridge_state(tmp_path)
    assert _read_state(tmp_path).offset == 0
