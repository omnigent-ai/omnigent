"""Finding where Claude Code's own ``/rewind`` cut a native conversation."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.harnesses.claude_native.rewind import (
    RewindMark,
    find_branched_prompt,
)

_AGENT = "claude-native-ui"
_RULE = "─" * 40
_NOW = 1_800_000_000.0


def _stamp(seconds_ago: float) -> str:
    """Return the ISO timestamp Claude would write *seconds_ago* before ``_NOW``."""
    from datetime import UTC, datetime

    return datetime.fromtimestamp(_NOW - seconds_ago, tz=UTC).isoformat().replace("+00:00", "Z")


def _prompt(uuid: str, parent: str | None, text: str, *, seconds_ago: float = 60) -> dict:
    return {
        "type": "user",
        "uuid": uuid,
        "parentUuid": parent,
        "timestamp": _stamp(seconds_ago),
        "message": {"role": "user", "content": text},
    }


def _reply(uuid: str, parent: str, text: str, *, seconds_ago: float = 59) -> dict:
    return {
        "type": "assistant",
        "uuid": uuid,
        "parentUuid": parent,
        "timestamp": _stamp(seconds_ago),
        "requestId": f"req_{uuid}",
        "message": {
            "role": "assistant",
            "id": f"msg_{uuid}",
            "content": [{"type": "text", "text": text}],
        },
    }


def _turn_end(uuid: str, parent: str) -> dict:
    return {"type": "system", "subtype": "turn_duration", "uuid": uuid, "parentUuid": parent}


def _write(path: Path, records: list[dict]) -> list[int]:
    """Write *records* and return the byte offset each one starts at."""
    offsets: list[int] = []
    with path.open("wb") as handle:
        for record in records:
            offsets.append(handle.tell())
            handle.write(json.dumps(record).encode() + b"\n")
    return offsets


def _end(path: Path) -> int:
    return path.stat().st_size


def _three_turns() -> list[dict]:
    return [
        _prompt("p1", None, "first question", seconds_ago=300),
        _reply("a1", "p1", "first answer", seconds_ago=299),
        _turn_end("t1", "a1"),
        _prompt("p2", "t1", "second question", seconds_ago=200),
        _reply("a2", "p2", "second answer", seconds_ago=199),
        _turn_end("t2", "a2"),
        _prompt("p3", "t2", "third question", seconds_ago=100),
        _reply("a3", "p3", "third answer", seconds_ago=99),
        _turn_end("t3", "a3"),
    ]


def _response_id_of_reply(path: Path, uuid: str) -> str:
    """Return the response id the forwarder posts the assistant record *uuid* under."""
    from omnigent.harnesses.claude_native.bridge import read_transcript_items_from_offset

    items = read_transcript_items_from_offset(path, 0, start_line=0, agent_name=_AGENT).items
    return next(item.response_id for item in items if item.source_id.startswith(f"{uuid}:"))


def test_ordinary_next_prompt_is_not_a_rewind(tmp_path: Path) -> None:
    """A prompt that follows the last turn's end continues the conversation."""
    path = tmp_path / "t.jsonl"
    records = [*_three_turns(), _prompt("p4", "t3", "fourth question")]
    offsets = _write(path, records)

    assert (
        find_branched_prompt(path, cursor=offsets[-1], end=_end(path), agent_name=_AGENT) is None
    )


def test_prompt_continuing_from_an_older_record_is_a_rewind(tmp_path: Path) -> None:
    """Continuing from turn 1's end keeps turn 1's reply as the last kept item."""
    path = tmp_path / "t.jsonl"
    records = [*_three_turns(), _prompt("p4", "t1", "second question again")]
    offsets = _write(path, records)

    branched = find_branched_prompt(path, cursor=offsets[-1], end=_end(path), agent_name=_AGENT)

    assert branched is not None
    assert branched.offset == offsets[-1]
    assert branched.point.parent_uuid == "t1"
    assert branched.point.kept_response_id == _response_id_of_reply(path, "a1")


def test_a_rewind_already_acted_on_is_not_found_again(tmp_path: Path) -> None:
    """The prompt that continues a rewound conversation is not another rewind."""
    path = tmp_path / "t.jsonl"
    offsets = _write(path, [*_three_turns(), _prompt("p4", "t1", "second question again")])
    mark = RewindMark(parent_uuid="t1", resume_offset=offsets[-1])

    assert (
        find_branched_prompt(
            path, cursor=offsets[-1], end=_end(path), agent_name=_AGENT, mark=mark
        )
        is None
    )


def test_later_rewind_to_the_same_record_is_found_again(tmp_path: Path) -> None:
    """Only the first prompt after a rewind is exempt; rewinding to the same point again is not."""
    path = tmp_path / "t.jsonl"
    records = [
        *_three_turns(),
        _prompt("p4", "t1", "second question again"),
        _reply("a4", "p4", "other answer"),
        _turn_end("t4", "a4"),
        _prompt("p5", "t1", "second question, third try"),
    ]
    offsets = _write(path, records)
    mark = RewindMark(parent_uuid="t1", resume_offset=offsets[9])

    branched = find_branched_prompt(
        path, cursor=offsets[-1], end=_end(path), agent_name=_AGENT, mark=mark
    )

    assert branched is not None
    assert branched.offset == offsets[-1]
    assert branched.point.parent_uuid == "t1"


def test_a_rewind_after_an_ordinary_prompt_in_the_same_backlog_is_found(tmp_path: Path) -> None:
    """An ordinary prompt ahead of a rewinding one in the unread batch does not hide it."""
    path = tmp_path / "t.jsonl"
    records = [
        *_three_turns(),
        _prompt("p4", "t3", "fourth question"),
        _reply("a4", "p4", "fourth answer"),
        _turn_end("t4", "a4"),
        _prompt("p5", "t1", "second question again"),
    ]
    offsets = _write(path, records)

    branched = find_branched_prompt(path, cursor=offsets[9], end=_end(path), agent_name=_AGENT)

    assert branched is not None
    assert branched.offset == offsets[-1]
    assert branched.point.parent_uuid == "t1"


def test_a_prompt_past_the_snapshot_end_is_not_looked_at(tmp_path: Path) -> None:
    """A prompt written after the snapshot is left for the next poll, not half-handled."""
    path = tmp_path / "t.jsonl"
    records = [*_three_turns(), _prompt("p4", "t1", "second question again")]
    offsets = _write(path, records)

    assert (
        find_branched_prompt(path, cursor=offsets[-1], end=offsets[-1], agent_name=_AGENT) is None
    )


def test_unforwarded_reply_between_prompts_keeps_the_prompt_ordinary(tmp_path: Path) -> None:
    """Records written after the last prompt but not yet forwarded are the current turn."""
    path = tmp_path / "t.jsonl"
    records = [
        *_three_turns()[:4],
        _reply("a2", "p2", "second answer"),
        _prompt("p3", "a2", "queued follow-up"),
    ]
    offsets = _write(path, records)

    assert find_branched_prompt(path, cursor=offsets[4], end=_end(path), agent_name=_AGENT) is None


def test_first_prompt_has_nothing_to_compare_with(tmp_path: Path) -> None:
    """With no earlier prompt, a parentless prompt is not a rewind."""
    path = tmp_path / "t.jsonl"
    _write(path, [_prompt("p1", None, "first question")])

    assert find_branched_prompt(path, cursor=0, end=_end(path), agent_name=_AGENT) is None


def test_a_parentless_prompt_after_history_is_a_rewind_to_an_empty_conversation(
    tmp_path: Path,
) -> None:
    """Rewinding before the first prompt leaves the next prompt with no parent."""
    path = tmp_path / "t.jsonl"
    records = [*_three_turns(), _prompt("p4", None, "a fresh start")]
    offsets = _write(path, records)

    branched = find_branched_prompt(path, cursor=offsets[-1], end=_end(path), agent_name=_AGENT)

    assert branched is not None
    assert branched.offset == offsets[-1]
    assert branched.point.kept_response_id is None
    assert branched.point.parent_uuid is None
    assert branched.point.abandoned is not None
    assert branched.point.abandoned.uuid == "p1"


def test_the_first_prompt_after_an_empty_rewind_is_exempt_once(tmp_path: Path) -> None:
    """The parentless prompt that continues an empty rewind is not found a second time."""
    path = tmp_path / "t.jsonl"
    records = [*_three_turns(), _prompt("p4", None, "a fresh start")]
    offsets = _write(path, records)
    mark = RewindMark(parent_uuid=None, resume_offset=offsets[-1])

    assert (
        find_branched_prompt(
            path, cursor=offsets[-1], end=_end(path), agent_name=_AGENT, mark=mark
        )
        is None
    )
