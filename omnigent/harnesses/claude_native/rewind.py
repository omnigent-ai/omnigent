"""Find where a Claude Code ``/rewind`` cut a native session's conversation.

Claude Code rewinds in memory and writes nothing when the rewind is confirmed.
The next prompt then continues from an earlier record, so the transcript keeps
the abandoned turns and grows a second branch: a record's ``parentUuid`` names
the record it follows. The forwarder mirrors records in file order, so without
this it would keep showing the abandoned turns and add the new branch after them.

Two signals reach the same question: where does the rewound conversation end?

* the confirmation dialog in the pane names the prompt that was rewound away,
  which is available before anything is written;
* a new prompt whose parent is older than the prompt before it, which is exact
  but only appears with the next prompt.

Every read here is bounded by a snapshot end offset the caller picks once per
poll, so detection, forwarding and the new session's cursor agree on which
records have been seen.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from omnigent.harnesses.claude_native.bridge import (
    ClaudeTranscriptItem,
    _transcript_items_from_entry,
    open_transcript,
)

# Records read before the cursor to find the prompt that precedes a new one.
# A longer turn is not compared, so a rewind inside it is not found.
_LOOKBACK_BYTES = 4 * 1024 * 1024
# Unforwarded records read looking for prompts.
_TAIL_SCAN_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class AbandonedPrompt:
    """
    The first prompt of the branch a rewind left behind.

    :param uuid: The prompt record's uuid.
    :param source_ids: Source ids of the items the forwarder posted for it.
    :param claude_session_id: The Claude session the record belongs to.
    :param text: The prompt's text, to find it among stored items when their ids no
        longer match the transcript's, e.g. in a continuation's copied history.
    """

    uuid: str
    source_ids: tuple[str, ...]
    claude_session_id: str | None
    text: str = ""


@dataclass(frozen=True)
class RewindPoint:
    """
    Where a rewind cut the conversation.

    :param kept_response_id: Response id of the last item the rewound
        conversation keeps, e.g. ``"resp_claude_ab12"``, or ``None`` when the
        rewind went back before the first item. Derived from the transcript, so
        it can differ from what the server stored; prefer ``abandoned``.
    :param parent_uuid: Record the next prompt continues from, or ``None``
        when it opens the conversation.
    :param abandoned: The first prompt rewound away, when it is known.
    """

    kept_response_id: str | None
    parent_uuid: str | None
    abandoned: AbandonedPrompt | None = None


@dataclass(frozen=True)
class RewindMark:
    """
    A rewind already acted on, so the prompt that continues it is not another one.

    :param parent_uuid: The record the conversation was rewound to.
    :param resume_offset: Where the new session's transcript cursor started.
    """

    parent_uuid: str | None
    resume_offset: int


@dataclass(frozen=True)
class BranchedPrompt:
    """
    A new prompt that continues from an earlier record than the last prompt did.

    :param offset: Byte offset of the prompt record.
    :param point: Where the conversation stood before it.
    """

    offset: int
    point: RewindPoint


@dataclass(frozen=True)
class _Record:
    offset: int
    entry: dict[str, object]


def _read_records(
    path: Path, start: int, end: int | None, transcript_root: Path | None = None
) -> Iterator[_Record]:
    """Yield the complete JSON object records in ``[start, end)``, skipping the rest."""
    with (
        path.open("rb") if transcript_root is None else open_transcript(path, transcript_root)
    ) as handle:
        yield from _handle_records(handle, start, end)


def _handle_records(handle: BinaryIO, start: int, end: int | None) -> Iterator[_Record]:
    """Yield the complete JSON object records in ``[start, end)`` of an open transcript."""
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


def _is_human_prompt(items: list[ClaudeTranscriptItem]) -> bool:
    return any(
        item.item_type == "message"
        and item.data.get("role") == "user"
        and not item.data.get("is_meta")
        and not item.is_compact_summary
        for item in items
    )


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


def _abandoned_prompt(
    record: _Record, items: list[ClaudeTranscriptItem]
) -> AbandonedPrompt | None:
    uuid = _chained_uuid(record.entry)
    if uuid is None or not _is_human_prompt(items):
        return None
    session = record.entry.get("sessionId")
    return AbandonedPrompt(
        uuid=uuid,
        source_ids=tuple(item.source_id for item in items),
        claude_session_id=session if isinstance(session, str) else None,
        text="\n".join(_prompt_text(item) for item in items if _prompt_text(item)),
    )


def _point_before(
    path: Path,
    parent_uuid: str,
    *,
    end: int,
    agent_name: str,
    transcript_root: Path | None = None,
) -> RewindPoint | None:
    """
    Find where the conversation stands when it continues from *parent_uuid*.

    Items are parsed in file order, as the forwarder parsed them, so each carries
    the response id it was posted with. The kept conversation is the chain of
    records leading to *parent_uuid*; its newest item decides the cut. The first
    prompt after *parent_uuid* in the file, written before *end*, is the one the
    rewind abandoned.

    :param path: Claude transcript path.
    :param parent_uuid: Record the conversation continues from.
    :param end: Byte offset where reading stops.
    :param agent_name: Agent name the parser stamps on items.
    :param transcript_root: A sandboxed session's transcript root, or ``None``.
    :returns: The point, or ``None`` when *parent_uuid* is not in the file.
    """
    parents: dict[str, str | None] = {}
    last_item_response: dict[str, str] = {}
    abandoned: AbandonedPrompt | None = None
    active_response_id: str | None = None
    for line_number, record in enumerate(_read_records(path, 0, end, transcript_root), start=1):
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
        if abandoned is None and _parent_uuid(record.entry) == parent_uuid:
            abandoned = _abandoned_prompt(record, items)
    if parent_uuid not in parents:
        return None
    seen: set[str] = set()
    cursor: str | None = parent_uuid
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        if cursor in last_item_response:
            return RewindPoint(last_item_response[cursor], parent_uuid, abandoned)
        cursor = parents.get(cursor)
    return RewindPoint(None, parent_uuid, abandoned)


def _empty_point(
    path: Path, *, end: int, agent_name: str, transcript_root: Path | None = None
) -> RewindPoint:
    """Where a conversation rewound to before its first prompt stands: nothing is kept."""
    for record in _read_records(path, 0, end, transcript_root):
        if _parent_uuid(record.entry) is None and (
            human_prompt_item(record.entry, offset=record.offset, agent_name=agent_name)
        ):
            _, items = _transcript_items_from_entry(
                record.entry,
                line_number=0,
                record_offset=record.offset,
                agent_name=agent_name,
                current_response_id=None,
            )
            return RewindPoint(None, None, _abandoned_prompt(record, items))
    return RewindPoint(None, None)


def find_branched_prompt(
    path: Path,
    *,
    cursor: int,
    end: int,
    agent_name: str,
    mark: RewindMark | None = None,
    transcript_root: Path | None = None,
) -> BranchedPrompt | None:
    """
    Find the first unforwarded prompt in ``[cursor, end)`` that rewound the conversation.

    A prompt normally follows a record written after the prompt before it. One
    that follows an older record continues from a rewind. Successive prompts in
    the snapshot are compared in turn, so an ordinary prompt ahead of a
    rewinding one does not hide it. The check reads the unforwarded tail, then a
    bounded stretch before it only when the tail holds a prompt; the whole file
    is read only once a rewind is found.

    :param path: Claude transcript path.
    :param cursor: Byte offset up to which records are already forwarded.
    :param end: Snapshot end; records from here on are not looked at.
    :param agent_name: Agent name the parser stamps on items.
    :param mark: A rewind already acted on. Only the first prompt after its
        resume offset is exempt, so a later rewind to the same record is found.
    :param transcript_root: A sandboxed session's transcript root, so every read stays
        under it, or ``None``. A refused read compares nothing.
    :returns: The branched prompt, or ``None`` when no prompt in the snapshot
        rewinds, none has arrived, or the conversation cannot be compared.
    """
    try:
        if transcript_root is None:
            end = min(end, path.stat().st_size, cursor + _TAIL_SCAN_BYTES)
            if end <= cursor:
                return None
            tail = [
                (
                    record,
                    human_prompt_item(record.entry, offset=record.offset, agent_name=agent_name),
                )
                for record in _read_records(path, cursor, end)
            ]
        else:
            # A stat by path would follow a symlink, so the size comes from the confined handle.
            with open_transcript(path, transcript_root) as handle:
                end = min(end, os.fstat(handle.fileno()).st_size, cursor + _TAIL_SCAN_BYTES)
                if end <= cursor:
                    return None
                tail = [
                    (
                        record,
                        human_prompt_item(
                            record.entry, offset=record.offset, agent_name=agent_name
                        ),
                    )
                    for record in _handle_records(handle, cursor, end)
                ]
        if not any(prompt for _, prompt in tail):
            return None
        since_previous_prompt: set[str] | None = None
        resume_prompt_seen = False
        window_start = max(0, cursor - _LOOKBACK_BYTES)
        if window_start:
            # A window starting mid-record would yield one undecodable line; start on the next.
            window_start = _next_line_start(path, window_start, transcript_root)
        for record in _read_records(path, window_start, cursor, transcript_root):
            if human_prompt_item(record.entry, offset=record.offset, agent_name=agent_name):
                since_previous_prompt = set()
                if mark is not None and record.offset >= mark.resume_offset:
                    resume_prompt_seen = True
            if since_previous_prompt is not None and (uuid := _chained_uuid(record.entry)):
                since_previous_prompt.add(uuid)
        # A window that starts after the resume offset cannot say whether the
        # continuation has passed, so it is taken as passed.
        if mark is not None and window_start > mark.resume_offset:
            resume_prompt_seen = True
        for record, prompt in tail:
            uuid = _chained_uuid(record.entry)
            if prompt is None:
                if since_previous_prompt is not None and uuid:
                    since_previous_prompt.add(uuid)
                continue
            parent = _parent_uuid(record.entry)
            exempt = (
                mark is not None
                and not resume_prompt_seen
                and record.offset >= mark.resume_offset
                and parent == mark.parent_uuid
            )
            if mark is not None and record.offset >= mark.resume_offset:
                resume_prompt_seen = True
            if (
                since_previous_prompt is not None
                and (parent is None or parent not in since_previous_prompt)
                and not exempt
            ):
                if parent is None:
                    # A prompt with no parent after history opens the conversation anew.
                    point = _empty_point(
                        path,
                        end=record.offset,
                        agent_name=agent_name,
                        transcript_root=transcript_root,
                    )
                else:
                    point = _point_before(
                        path,
                        parent,
                        end=record.offset,
                        agent_name=agent_name,
                        transcript_root=transcript_root,
                    )
                return None if point is None else BranchedPrompt(record.offset, point)
            since_previous_prompt = {uuid} if uuid else set()
    except OSError:
        return None
    return None


def examined_end(path: Path, *, cursor: int, end: int, transcript_root: Path | None = None) -> int:
    """
    Return how far the rewind checks look into ``[cursor, end)``, as a record boundary.

    Detection reads a bounded stretch, so a larger backlog must not be forwarded past it:
    a prompt beyond would be posted to the session it branched away from before anything
    had looked at it. Forwarding up to this offset leaves the rest for a later poll, which
    reads it from a new cursor.

    :param path: Claude transcript path.
    :param cursor: Byte offset up to which records are already forwarded.
    :param end: The snapshot end the poll would forward up to.
    :param transcript_root: A sandboxed session's transcript root, or ``None``. A refused
        read examines nothing.
    :returns: *end*, or the end of the last complete record that starts within the
        bounded stretch; never less than *cursor*.
    """
    limit = cursor + _TAIL_SCAN_BYTES
    if end <= limit:
        return end
    boundary = cursor
    try:
        with (
            path.open("rb") if transcript_root is None else open_transcript(path, transcript_root)
        ) as handle:
            handle.seek(cursor)
            offset = cursor
            for raw in handle:
                if offset >= limit or offset >= end:
                    break
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                boundary = offset
    except OSError:
        return cursor
    return min(boundary, end)


def _next_line_start(path: Path, offset: int, transcript_root: Path | None = None) -> int:
    with (
        path.open("rb") if transcript_root is None else open_transcript(path, transcript_root)
    ) as handle:
        handle.seek(offset)
        handle.readline()
        return handle.tell()


def _prompt_text(item: ClaudeTranscriptItem) -> str:
    content = item.data.get("content")
    parts = content if isinstance(content, list) else []
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )
