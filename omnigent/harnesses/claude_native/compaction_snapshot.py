"""Read the context a Claude Code compaction leaves, from its transcript records.

A compaction writes a ``compact_boundary`` system record and an ``isCompactSummary``
user record. The boundary's ``compactMetadata`` can also name recent records Claude
kept outside the summary, and an ``invoked_skills`` attachment after the summary
carries the skills invoked before it. The live forwarder and the session importer
both build the post-compaction context from these records; only the forwarder adds
the skills.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple

_logger = logging.getLogger(__name__)


# Snapshot entry key holding a Claude attachment payload to write back on resume.
CLAUDE_ATTACHMENT_KEY = "claude_attachment"


class PreservedCompactionSnapshot(NamedTuple):
    """A compaction's summary and the records it kept, in the order Claude resumes them."""

    # (record uuid, snapshot entry) for each record that reaches the model.
    entries: list[tuple[str, dict[str, object]]]
    # Every record the snapshot accounts for, including skipped hidden ones.
    covered: set[str]


def compaction_snapshot_message(
    role: object, message: Mapping[object, object], content: object
) -> dict[str, object]:
    """
    Build one snapshot entry from a Claude transcript record.

    Claude Code writes one record per content block and rejoins records that
    share ``message.id`` into one API message on resume, so that id travels
    with the snapshot as ``message_id``.
    """
    snapshot: dict[str, object] = {"type": "message", "role": role, "content": content}
    message_id = message.get("id")
    if isinstance(message_id, str) and message_id:
        snapshot["message_id"] = message_id
    return snapshot


def compaction_summary_boundary(
    records: Mapping[str, dict[str, object]], summary: Mapping[str, object]
) -> dict[str, object] | None:
    """Find the summary's boundary through optional Claude attachment records."""
    parent_uuid = summary.get("parentUuid")
    seen: set[str] = set()
    while isinstance(parent_uuid, str) and parent_uuid not in seen:
        seen.add(parent_uuid)
        parent = records.get(parent_uuid)
        if parent is None:
            return None
        if parent.get("type") == "system" and parent.get("subtype") == "compact_boundary":
            return parent
        if parent.get("type") != "attachment":
            return None
        parent_uuid = parent.get("parentUuid")
    return None


def read_transcript_records(
    transcript_path: Path,
    *,
    keep: Callable[[dict[str, object]], bool] | None = None,
    skip_undecodable: bool = False,
) -> dict[str, dict[str, object]]:
    """Return a Claude transcript's records that carry a ``uuid``, keyed by it.

    A line that isn't valid JSON is skipped. One that isn't valid UTF-8 raises
    ``UnicodeDecodeError`` unless ``skip_undecodable``, as the transcript parser does.
    ``keep``, when given, picks the records to return.
    """
    records: dict[str, dict[str, object]] = {}
    with transcript_path.open("rb") as transcript:
        for line in transcript:
            try:
                record = json.loads(line.decode("utf-8"))
            except UnicodeDecodeError:
                if not skip_undecodable:
                    raise
                continue
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get("uuid"), str):
                continue
            if keep is None or keep(record):
                records[record["uuid"]] = record
    return records


def preserved_compaction_snapshot(
    records: Mapping[str, dict[str, object]], summary_uuid: str
) -> PreservedCompactionSnapshot | None:
    """Return the summary and the records its compaction kept, or ``None`` if it kept none.

    Visibility matches claude_agent_sdk._internal.sessions._is_visible_message.

    :param records: The transcript's records by uuid, from :func:`read_transcript_records`.
    :param summary_uuid: The ``isCompactSummary`` record the snapshot is bound to.
    :raises ValueError: When the summary, its boundary, or a kept record is missing
        or malformed, so a caller can retry or fall back instead of dropping context.
    """
    summary = records.get(summary_uuid)
    if (
        summary is None
        or summary.get("type") != "user"
        or summary.get("isCompactSummary") is not True
        or not isinstance(summary.get("parentUuid"), str)
    ):
        raise ValueError("Claude compaction summary identity is not available")
    boundary = compaction_summary_boundary(records, summary)
    if boundary is None:
        raise ValueError("Claude compaction summary boundary is not available")
    metadata = boundary.get("compactMetadata")
    if not isinstance(metadata, dict):
        return None
    if "preservedMessages" not in metadata and "preservedSegment" not in metadata:
        return None
    preserved = metadata.get("preservedMessages")
    segment = metadata.get("preservedSegment")
    primary_is_valid = (
        isinstance(preserved, dict)
        and isinstance(preserved.get("anchorUuid"), str)
        and isinstance(preserved.get("uuids"), list)
        and all(isinstance(uid, str) for uid in preserved["uuids"])
    )
    segment_is_valid = (
        isinstance(segment, dict)
        and isinstance(segment.get("anchorUuid"), str)
        and isinstance(segment.get("headUuid"), str)
        and isinstance(segment.get("tailUuid"), str)
    )
    if not primary_is_valid and not segment_is_valid:
        raise ValueError("Invalid Claude preserved compaction metadata")

    if primary_is_valid:
        assert isinstance(preserved, dict)
        anchor = preserved.get("anchorUuid")
        retained_ids_value = preserved.get("uuids")
        if not isinstance(retained_ids_value, list) or not all(
            isinstance(uid, str) for uid in retained_ids_value
        ):
            raise ValueError("Invalid Claude preserved-message references")
        retained_ids = retained_ids_value
    else:
        assert isinstance(segment, dict)
        anchor = segment.get("anchorUuid")
        head, cursor = segment.get("headUuid"), segment.get("tailUuid")
        retained_ids = []
        seen: set[str] = set()
        while isinstance(cursor, str) and cursor not in seen:
            seen.add(cursor)
            retained_ids.append(cursor)
            if cursor == head:
                break
            retained = records.get(cursor)
            cursor = retained.get("parentUuid") if retained else None
        else:
            raise ValueError("Incomplete Claude preserved segment")
        retained_ids.reverse()

    if not isinstance(anchor, str):
        raise ValueError("Invalid Claude compaction summary reference")
    summary = records.get(anchor)
    if (
        summary is None
        or summary.get("type") != "user"
        or summary.get("isCompactSummary") is not True
        or compaction_summary_boundary(records, summary) != boundary
    ):
        raise ValueError("Claude compaction summary is not available yet")
    if anchor != summary_uuid:
        raise ValueError("Claude compaction summary does not match the active item")
    entries: list[tuple[str, dict[str, object]]] = []
    covered: set[str] = set()
    for uid in [anchor, *retained_ids]:
        if uid in covered:
            continue
        record = records.get(uid)
        if record is None:
            raise ValueError("Claude retained message is not available yet")
        covered.add(uid)
        role, message = record.get("type"), record.get("message")
        if record.get("isMeta") or record.get("isSidechain") or record.get("teamName"):
            continue
        if role not in ("user", "assistant"):
            continue
        if not isinstance(message, dict):
            raise ValueError("Claude retained message has no content")
        content = message.get("content")
        if not isinstance(content, (str, list)):
            raise ValueError("Claude retained message has no content")
        if not content:
            _logger.warning("Skipping empty Claude retained message")
            continue
        entries.append((uid, compaction_snapshot_message(role, message, content)))
    return PreservedCompactionSnapshot(entries, covered)


def _invoked_skills_entry(record: Mapping[str, object]) -> dict[str, object] | None:
    """Build a snapshot entry from an ``invoked_skills`` attachment record, if it is one."""
    attachment = record.get("attachment")
    if record.get("type") != "attachment" or not isinstance(attachment, dict):
        return None
    skills = attachment.get("skills")
    if attachment.get("type") != "invoked_skills" or not isinstance(skills, list):
        return None
    # Other harnesses replay the entry as text; Claude renders the attachment itself.
    rendered = record.get("rendered")
    parts = rendered if isinstance(rendered, list) else []
    texts = [part.get("content") for part in parts if isinstance(part, dict)]
    if not any(isinstance(text, str) and text for text in texts):
        texts = [skill.get("content") for skill in skills if isinstance(skill, dict)]
    text = "\n\n".join(text for text in texts if isinstance(text, str) and text)
    if not text:
        return None
    return {"type": "message", "role": "user", "content": text, CLAUDE_ATTACHMENT_KEY: attachment}


def with_invoked_skills(
    records: Mapping[str, dict[str, object]],
    entries: list[tuple[str, dict[str, object]]],
    *,
    summary_uuid: str,
    retained: set[str],
) -> list[tuple[str, dict[str, object]]]:
    """Add the skills Claude re-attached after the summary to a compaction snapshot.

    Claude's ``--resume`` restores invoked skills only from these attachments, so
    without them a resumed session loses its skills. An attachment descending from the
    summary or a kept record goes after those records, where Claude places it.

    :param records: The transcript's records by uuid, from :func:`read_transcript_records`.
    :param entries: The snapshot's (record uuid, entry) pairs, summary first.
    :param summary_uuid: The ``isCompactSummary`` record the snapshot is bound to.
    :param retained: Uuids of the summary and the records its compaction kept.
    :returns: The entries with each ``invoked_skills`` attachment of this compaction.
    """
    snapshot = list(entries)
    compaction = retained | {summary_uuid}
    for uid, record in records.items():
        entry = _invoked_skills_entry(record)
        if entry is None:
            continue
        ancestors: set[str] = set()
        parent_uuid = record.get("parentUuid")
        while isinstance(parent_uuid, str) and parent_uuid not in ancestors:
            ancestors.add(parent_uuid)
            if parent_uuid in compaction:
                break
            parent = records.get(parent_uuid) or {}
            if parent.get("isCompactSummary") or parent.get("subtype") == "compact_boundary":
                break
            parent_uuid = parent.get("parentUuid")
        if not ancestors & compaction:
            continue
        position = 1 + max(
            (
                index
                for index, (entry_uid, _) in enumerate(snapshot)
                if entry_uid in ancestors or entry_uid in retained
            ),
            default=len(snapshot) - 1,
        )
        snapshot.insert(position, (uid, entry))
    return snapshot
