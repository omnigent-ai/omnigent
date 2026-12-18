"""Unit tests for the copilot-native events.jsonl → session forwarder.

Covers the pure mapping layer (:func:`_event_to_item`, :func:`_event_to_terminal`,
:func:`_event_to_compaction`) and the durable-offset reader
(:func:`_read_new_forward_events`) against event shapes captured from a real
``copilot`` v1.0.122 ``session-state/<id>/events.jsonl``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.harnesses.copilot_native.forwarder import (
    _CompactionStatus,
    _ForwardState,
    _MirrorItem,
    _read_new_forward_events,
    _read_state,
    _TerminalStatus,
    _write_state,
    clear_copilot_bridge_state,
)


def _event(event_type: str, data: dict, event_id: str) -> dict:
    return {"type": event_type, "data": data, "id": event_id, "timestamp": "t", "parentId": None}


def _write_lines(path: Path, events: list[dict]) -> None:
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def test_user_message_mirrored(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(
        events_file,
        [_event("user.message", {"content": "fix the bug"}, "u1")],
    )
    actions, offset, _ = _read_new_forward_events(events_file, 0, set(), "copilot-native-ui", "")
    assert len(actions) == 1
    item = actions[0]
    assert isinstance(item, _MirrorItem)
    assert item.item_data["role"] == "user"
    assert item.item_data["content"] == [{"type": "input_text", "text": "fix the bug"}]
    assert item.response_id == "copilot:u1"
    assert offset == events_file.stat().st_size


def test_memory_and_system_sourced_user_rows_skipped(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(
        events_file,
        [
            _event(
                "user.message",
                {
                    "content": "",
                    "transformedContent": "<memories>x</memories>",
                    "source": "memory",
                },
                "m1",
            ),
            _event("user.message", {"content": "real"}, "u1"),
        ],
    )
    actions, _, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert [a.uuid for a in actions] == ["u1"]


def test_assistant_message_mirrored_tool_only_skipped(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(
        events_file,
        [
            _event(
                "assistant.message",
                {"messageId": "m1", "content": "On it.\n", "toolRequests": []},
                "a1",
            ),
            _event(
                "assistant.message",
                {"messageId": "m2", "content": "", "toolRequests": [{"name": "bash"}]},
                "a2",
            ),
        ],
    )
    actions, _, last = _read_new_forward_events(events_file, 0, set(), "copilot-native-ui", "")
    assert len(actions) == 1
    item = actions[0]
    assert item.item_data["role"] == "assistant"
    assert item.item_data["agent"] == "copilot-native-ui"
    assert item.item_data["content"][0]["text"] == "On it."
    assert last == "On it."


def test_attachment_marker_stripped_from_mirrored_text(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(
        events_file,
        [_event("user.message", {"content": "[Attached: /tmp/x.png]\ndo the thing"}, "u1")],
    )
    actions, _, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert actions[0].item_data["content"][0]["text"] == "do the thing"


def test_turn_end_posts_idle_with_last_assistant_text(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(
        events_file,
        [
            _event("assistant.message", {"content": "done."}, "a1"),
            _event("assistant.turn_end", {"turnId": "0"}, "t1"),
        ],
    )
    actions, _, last = _read_new_forward_events(events_file, 0, set(), "a", "")
    terminal = actions[-1]
    assert isinstance(terminal, _TerminalStatus)
    assert terminal.status == "idle"
    assert terminal.output == "done."
    assert last == ""


def test_shutdown_is_terminal(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(events_file, [_event("session.shutdown", {"shutdownType": "routine"}, "s1")])
    actions, _, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert isinstance(actions[0], _TerminalStatus) and actions[0].status == "idle"


def test_session_error_posts_failed_with_message(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    quota = {
        "errorType": "quota",
        "statusCode": 402,
        "message": "You have exceeded your monthly quota",
    }
    _write_lines(
        events_file,
        [
            _event("user.message", {"content": "reply with OK"}, "u1"),
            _event("session.error", quota, "e1"),
            _event("session.error", {"errorType": "rate_limit"}, "e2"),
        ],
    )
    actions, _, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    failed = [action for action in actions if isinstance(action, _TerminalStatus)]
    assert [(action.status, action.output) for action in failed] == [
        ("failed", "You have exceeded your monthly quota"),
        ("failed", "Copilot reported a rate_limit error."),
    ]


def test_subagent_session_error_ignored(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    error = _event("session.error", {"errorType": "model", "message": "boom"}, "e1")
    error["agentId"] = "sub-1"
    _write_lines(events_file, [error])
    actions, _, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert actions == []


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"compactionAttemptId": "c"}, "in_progress"),
        ({"success": True, "outcome": "applied"}, "completed"),
        ({"success": False}, "failed"),
    ],
)
def test_compaction_events(tmp_path: Path, data: dict, expected: str) -> None:
    etype = (
        "session.compaction_start" if expected == "in_progress" else "session.compaction_complete"
    )
    events_file = tmp_path / "events.jsonl"
    _write_lines(events_file, [_event(etype, data, "c1")])
    actions, _, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert isinstance(actions[0], _CompactionStatus) and actions[0].status == expected


def test_unrelated_events_ignored(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(
        events_file,
        [
            _event("session.start", {"sessionId": "s"}, "e1"),
            _event("hook.start", {}, "e2"),
            _event("tool.execution_start", {"toolName": "bash"}, "e3"),
            _event("session.usage_record", {}, "e4"),
            _event("reasoning", {}, "e5"),
            "not json at all",
            {"no_type": True},
        ],
    )
    actions, offset, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert actions == []
    assert offset == events_file.stat().st_size


def test_missing_event_id_skipped(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    events_file.write_text(json.dumps({"type": "user.message", "data": {"content": "x"}}) + "\n")
    actions, _, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert actions == []


def test_partial_line_not_consumed_until_newline(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    head = json.dumps(_event("user.message", {"content": "hi"}, "u1")) + "\n"
    events_file.write_text(head + '{"type":"user.mess')
    actions, offset, _ = _read_new_forward_events(events_file, 0, set(), "a", "")
    assert len(actions) == 1
    assert offset == len(head.encode())  # partial tail left for the next read


def test_dedup_skips_seen_uuids(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(events_file, [_event("user.message", {"content": "hi"}, "u1")])
    actions, _, _ = _read_new_forward_events(events_file, 0, {"u1"}, "a", "")
    assert actions == []


def test_truncation_rewinds_offset(tmp_path: Path) -> None:
    events_file = tmp_path / "events.jsonl"
    _write_lines(events_file, [_event("user.message", {"content": "new"}, "u2")])
    # offset beyond EOF → rewind to 0 and re-read.
    actions, offset, _ = _read_new_forward_events(events_file, 10_000, set(), "a", "")
    assert len(actions) == 1 and offset == events_file.stat().st_size


def test_missing_file_returns_empty(tmp_path: Path) -> None:
    actions, offset, _ = _read_new_forward_events(tmp_path / "nope.jsonl", 0, set(), "a", "")
    assert actions == [] and offset == 0


def test_state_round_trip_and_clear(tmp_path: Path) -> None:
    state = _ForwardState(offset=42, seen_uuids=["a", "b"], last_assistant_text="hi")
    assert _write_state(tmp_path, state) is True
    loaded = _read_state(tmp_path)
    assert loaded.offset == 42
    assert loaded.seen_uuids == ["a", "b"]
    assert loaded.last_assistant_text == "hi"
    clear_copilot_bridge_state(tmp_path)
    assert _read_state(tmp_path).offset == 0
