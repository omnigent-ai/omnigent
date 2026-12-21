"""Find where a Claude Code ``/rewind`` cut a native session's conversation.

Claude Code rewinds in memory and writes nothing when the rewind is confirmed.
The next prompt then continues from an earlier record, so the transcript keeps
the abandoned turns and grows a second branch: a record's ``parentUuid`` names
the record it follows. The forwarder mirrors records in file order, so without
this it would keep showing the abandoned turns and add the new branch after them.

Two signals reach the same question: which prompt is the last one the rewound
conversation keeps?

* the confirmation dialog in the pane names the prompt that was rewound away,
  which is available before anything is written;
* a new prompt whose parent is older than the prompt before it, which is exact
  but only appears with the next prompt.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from omnigent.harnesses.claude_native.bridge import (
    ClaudeTranscriptItem,
    RewindConfirmation,
    _transcript_items_from_entry,
    prompt_matches_quote,
)

# Records read before the cursor to find the prompt that precedes a new one.
# A longer turn is not compared, so a rewind inside it waits for the dialog signal.
_LOOKBACK_BYTES = 4 * 1024 * 1024
# Unforwarded records read looking for the next prompt.
_TAIL_SCAN_BYTES = 8 * 1024 * 1024
# Slack on the dialog's own rounding of "32s ago" plus the lag before it is read.
_AGE_SLACK_SECONDS = 10.0


@dataclass(frozen=True)
class RewindPoint:
    """
    Where a rewind cut the conversation.

    :param kept_response_id: Response id of the last item the rewound
        conversation keeps, e.g. ``"resp_claude_ab12"``, or ``None`` when the
        rewind went back before the first item.
    :param parent_uuid: Record the next prompt continues from, or ``None``
        when it opens the conversation.
    """

    kept_response_id: str | None
    parent_uuid: str | None


@dataclass(frozen=True)
class _Record:
    offset: int
    entry: dict[str, object]


def _read_records(path: Path, start: int, end: int | None) -> Iterator[_Record]:
    """Yield the complete JSON object records in ``[start, end)``, skipping the rest."""
    with path.open("rb") as handle:
        handle.seek(start)
        offset = start
        for raw in handle:
            if end is not None and offset >= end:
                return
            line_offset = offset
            offset += len(raw)
            if not raw.endswith(b"\n"):
                return
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if isinstance(entry, dict):
                yield _Record(line_offset, entry)


def _chained_uuid(entry: dict[str, object]) -> str | None:
    """Return the record's uuid when it sits on the main conversation chain."""
    uuid = entry.get("uuid")
    if entry.get("isSidechain") is True or not isinstance(uuid, str):
        return None
    return uuid


def _parent_uuid(entry: dict[str, object]) -> str | None:
    parent = entry.get("parentUuid")
    return parent if isinstance(parent, str) else None


def human_prompt_item(
    entry: dict[str, object], *, offset: int, agent_name: str
) -> ClaudeTranscriptItem | None:
    """
    Return the message item a person's prompt record mirrors as, else ``None``.

    :param entry: A decoded transcript record.
    :param offset: Byte offset of the record, for its source id.
    :param agent_name: Agent name the parser stamps on items.
    :returns: The user message item, which excludes hidden context, tool
        results, slash commands and compaction summaries.
    """
    if entry.get("type") != "user" or _chained_uuid(entry) is None:
        return None
    _, items = _transcript_items_from_entry(
        entry,
        line_number=0,
        record_offset=offset,
        agent_name=agent_name,
        current_response_id=None,
    )
    return next(
        (
            item
            for item in items
            if item.item_type == "message"
            and item.data.get("role") == "user"
            and not item.data.get("is_meta")
            and not item.is_compact_summary
        ),
        None,
    )


def _kept_response_id(
    path: Path, parent_uuid: str, *, end: int | None, agent_name: str
) -> RewindPoint | None:
    """
    Find the last item the conversation keeps when it continues from *parent_uuid*.

    Items are parsed in file order, as the forwarder parsed them, so each carries
    the response id it was posted with. The kept conversation is the chain of
    records leading to *parent_uuid*; its newest item decides the cut.

    :param path: Claude transcript path.
    :param parent_uuid: Record the conversation continues from.
    :param end: Byte offset where reading stops, or ``None`` for the whole file.
    :param agent_name: Agent name the parser stamps on items.
    :returns: The cut, or ``None`` when *parent_uuid* is not in the file.
    """
    parents: dict[str, str | None] = {}
    last_item_response: dict[str, str] = {}
    active_response_id: str | None = None
    for line_number, record in enumerate(_read_records(path, 0, end), start=1):
        active_response_id, items = _transcript_items_from_entry(
            record.entry,
            line_number=line_number,
            record_offset=record.offset,
            agent_name=agent_name,
            current_response_id=active_response_id,
        )
        uuid = _chained_uuid(record.entry)
        if uuid is None:
            continue
        parents[uuid] = _parent_uuid(record.entry)
        if items:
            last_item_response[uuid] = items[-1].response_id
    if parent_uuid not in parents:
        return None
    seen: set[str] = set()
    cursor: str | None = parent_uuid
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        if cursor in last_item_response:
            return RewindPoint(last_item_response[cursor], parent_uuid)
        cursor = parents.get(cursor)
    return RewindPoint(None, parent_uuid)


@dataclass(frozen=True)
class BranchedPrompt:
    """
    A new prompt that continues from an earlier record than the last prompt did.

    :param offset: Byte offset of the prompt record.
    :param point: Where the conversation stood before it.
    """

    offset: int
    point: RewindPoint


def find_branched_prompt(
    path: Path, *, cursor: int, agent_name: str, known_parent_uuid: str | None = None
) -> BranchedPrompt | None:
    """
    Find the first unforwarded prompt that rewound the conversation.

    A prompt normally follows a record written after the prompt before it. One
    that follows an older record continues from a rewind. The check reads the
    unforwarded tail, then a bounded stretch before it only when the tail holds
    a prompt; the whole file is read only once a rewind is found.

    :param path: Claude transcript path.
    :param cursor: Byte offset up to which records are already forwarded.
    :param agent_name: Agent name the parser stamps on items.
    :param known_parent_uuid: Parent of a rewind already acted on, which is
        not found again when its prompt arrives.
    :returns: The branched prompt, or ``None`` when the next prompt does not
        rewind, none has arrived, or the conversation cannot be compared.
    """
    try:
        if path.stat().st_size <= cursor:
            return None
        tail_uuids: set[str] = set()
        prompt: _Record | None = None
        for record in _read_records(path, cursor, cursor + _TAIL_SCAN_BYTES):
            if human_prompt_item(record.entry, offset=record.offset, agent_name=agent_name):
                prompt = record
                break
            if (uuid := _chained_uuid(record.entry)) is not None:
                tail_uuids.add(uuid)
        if prompt is None:
            return None
        parent = _parent_uuid(prompt.entry)
        if parent is None or parent == known_parent_uuid or parent in tail_uuids:
            return None
        since_previous_prompt: set[str] | None = None
        window_start = max(0, cursor - _LOOKBACK_BYTES)
        if window_start:
            # A window starting mid-record would yield one undecodable line; start on the next.
            window_start = _next_line_start(path, window_start)
        for record in _read_records(path, window_start, cursor):
            if human_prompt_item(record.entry, offset=record.offset, agent_name=agent_name):
                since_previous_prompt = set()
            if since_previous_prompt is not None and (uuid := _chained_uuid(record.entry)):
                since_previous_prompt.add(uuid)
        if since_previous_prompt is None or parent in since_previous_prompt:
            return None
        point = _kept_response_id(path, parent, end=prompt.offset, agent_name=agent_name)
    except OSError:
        return None
    return None if point is None else BranchedPrompt(prompt.offset, point)


def _next_line_start(path: Path, offset: int) -> int:
    with path.open("rb") as handle:
        handle.seek(offset)
        handle.readline()
        return handle.tell()


def find_confirmed_rewind(
    path: Path,
    confirmation: RewindConfirmation,
    *,
    observed_at: float,
    agent_name: str,
) -> RewindPoint | None:
    """
    Find the rewind a confirmation dialog on the pane asked for.

    The dialog quotes the prompt it rewinds to and how long ago it was sent.
    Of the prompts on the live conversation, the one whose text and age agree
    is the one rewound away. Several that agree are left alone rather than
    guessed at; the next prompt then shows the rewind exactly.

    :param path: Claude transcript path.
    :param confirmation: The dialog the pane showed.
    :param observed_at: Unix time the dialog was read.
    :param agent_name: Agent name the parser stamps on items.
    :returns: The point before that prompt, or ``None`` when no single prompt matches.
    """
    parents: dict[str, str | None] = {}
    prompts: list[tuple[str, int, float | None, str]] = []
    leaf: str | None = None
    for record in _read_records(path, 0, None):
        uuid = _chained_uuid(record.entry)
        if uuid is None:
            continue
        parents[uuid] = _parent_uuid(record.entry)
        leaf = uuid
        item = human_prompt_item(record.entry, offset=record.offset, agent_name=agent_name)
        if item is None:
            continue
        prompts.append((uuid, record.offset, _record_time(record.entry), _prompt_text(item)))
    live: set[str] = set()
    cursor = leaf
    while cursor is not None and cursor not in live:
        live.add(cursor)
        cursor = parents.get(cursor)
    matches = [
        (uuid, offset)
        for uuid, offset, sent_at, text in prompts
        if uuid in live
        and prompt_matches_quote(text, confirmation.prompt)
        and _age_agrees(confirmation, sent_at, observed_at)
    ]
    if len(matches) != 1:
        return None
    uuid, offset = matches[0]
    parent = parents.get(uuid)
    if parent is None:
        return RewindPoint(None, None)
    return _kept_response_id(path, parent, end=offset, agent_name=agent_name)


def _prompt_text(item: ClaudeTranscriptItem) -> str:
    content = item.data.get("content")
    parts = content if isinstance(content, list) else []
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


def _record_time(entry: dict[str, object]) -> float | None:
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _age_agrees(
    confirmation: RewindConfirmation, sent_at: float | None, observed_at: float
) -> bool:
    if confirmation.age_seconds is None or sent_at is None:
        return True
    shown = confirmation.age_seconds
    unit = confirmation.age_unit_seconds
    age = observed_at - sent_at
    return shown - _AGE_SLACK_SECONDS <= age < shown + unit + _AGE_SLACK_SECONDS
