"""Claude Code transcript records around a compaction that kept recent turns."""

from __future__ import annotations

from typing import Any


def claude_record(
    kind: str,
    uid: str,
    parent: str | None,
    content: Any,
    *,
    session_id: str,
    message_id: str | None = None,
) -> dict[str, Any]:
    """One user or assistant transcript record, as Claude Code writes it."""
    message: dict[str, Any] = {"role": kind, "content": content}
    if message_id is not None:
        message["id"] = message_id
    return {
        "type": kind,
        "uuid": uid,
        "parentUuid": parent,
        "sessionId": session_id,
        "message": message,
    }


def retained_compaction_transcript(
    *, session_id: str, segment_only: bool = False
) -> list[dict[str, Any]]:
    """An older turn, then a request and tool pair the compaction kept, its boundary and summary.

    The boundary names the kept records with ``preservedSegment``, and also with
    ``preservedMessages`` unless ``segment_only``. The summary is the last record.
    """
    metadata: dict[str, Any] = {
        "trigger": "manual",
        "preservedSegment": {
            "headUuid": "request",
            "tailUuid": "result",
            "anchorUuid": "summary",
        },
    }
    if not segment_only:
        metadata["preservedMessages"] = {
            "anchorUuid": "summary",
            "uuids": ["request", "call", "result"],
        }
    return [
        claude_record(
            "user", "old", None, "older context already summarized", session_id=session_id
        ),
        claude_record(
            "user", "request", "old", "continue the retained request", session_id=session_id
        ),
        claude_record(
            "assistant",
            "call",
            "request",
            [
                {
                    "type": "tool_use",
                    "id": "call-1",
                    "name": "Read",
                    "input": {"file_path": "test.txt"},
                }
            ],
            session_id=session_id,
        ),
        claude_record(
            "user",
            "result",
            "call",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-1",
                    "content": "retained tool result",
                }
            ],
            session_id=session_id,
        ),
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "boundary",
            "parentUuid": None,
            "compactMetadata": metadata,
        },
        {
            **claude_record(
                "user", "summary", "boundary", "summary of older context", session_id=session_id
            ),
            "isCompactSummary": True,
            "isVisibleInTranscriptOnly": True,
        },
    ]
