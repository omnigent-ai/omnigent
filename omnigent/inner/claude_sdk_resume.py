"""Reattach a claude-sdk session to the Claude Code session that served it.

After each completed turn the executor records which Claude Code session
served an Omnigent session and a fingerprint of the history that turn
received. A new client (after a runner restart, an idle reap, or a rebuild)
resumes that Claude Code session only when Omnigent's history still extends
the recorded one by that turn's reply and fresh user input; anything else
(an edited or forked history, compaction, a turn from another harness, a
missing transcript) falls back to replaying Omnigent's history.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from omnigent.inner.executor import Message
from omnigent.process_logging import data_dir

logger = logging.getLogger(__name__)

_RECORD_VERSION = 1
# Roles a completed turn appends to history before the next user input.
_REPLY_ROLES = frozenset({"assistant", "tool_call", "tool_result"})


@dataclass(frozen=True)
class ClaudeResumeRecord:
    """
    The Claude Code session that last completed a turn for an Omnigent session.

    :param claude_session_id: Claude Code session id, e.g. ``"9f1c..."``.
    :param cwd: Resolved working directory the CLI ran in, e.g. ``"/home/me/repo"``.
    :param message_count: Number of messages the completed turn received.
    :param fingerprint: :func:`history_fingerprint` of those messages.
    """

    claude_session_id: str
    cwd: str
    message_count: int
    fingerprint: str


def _records_dir() -> Path:
    """Return ``<data-dir>/claude-sdk/resume``."""
    return data_dir() / "claude-sdk" / "resume"


def _record_path(session_key: str) -> Path:
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:32]
    return _records_dir() / f"{digest}.json"


def history_fingerprint(messages: list[Message]) -> str:
    """
    Hash the role and content of *messages*, the parts a Claude session sees.

    :param messages: Conversation history as inner :class:`Message` dicts.
    :returns: Hex SHA-256 digest.
    """
    digest = hashlib.sha256()
    for message in messages:
        entry = {"role": message.get("role"), "content": message.get("content")}
        digest.update(json.dumps(entry, sort_keys=True, default=str).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def read_resume_record(session_key: str) -> ClaudeResumeRecord | None:
    """
    Load the record for *session_key*, or ``None`` when absent or unreadable.

    :param session_key: Omnigent session id, e.g. ``"conv_abc123"``.
    :returns: The stored record, or ``None``.
    """
    try:
        payload = json.loads(_record_path(session_key).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Ignoring unreadable claude-sdk resume record for %s", session_key)
        return None
    if not isinstance(payload, dict) or payload.get("version") != _RECORD_VERSION:
        return None
    try:
        return ClaudeResumeRecord(
            claude_session_id=str(payload["claude_session_id"]),
            cwd=str(payload["cwd"]),
            message_count=int(payload["message_count"]),
            fingerprint=str(payload["fingerprint"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def write_resume_record(session_key: str, record: ClaudeResumeRecord) -> None:
    """
    Atomically store *record* for *session_key*, readable only by this user.

    :param session_key: Omnigent session id, e.g. ``"conv_abc123"``.
    :param record: The record to store.
    """
    target = _record_path(session_key)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {
        "version": _RECORD_VERSION,
        "claude_session_id": record.claude_session_id,
        "cwd": record.cwd,
        "message_count": record.message_count,
        "fingerprint": record.fingerprint,
    }
    handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".resume-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
        os.replace(temp_name, target)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def record_claude_session(
    session_key: str, history: list[Message], claude_session_id: str, cwd: Path
) -> None:
    """
    Record that *claude_session_id* completed a turn that received *history*.

    :param session_key: Omnigent session id, e.g. ``"conv_abc123"``.
    :param history: The completed turn's full history.
    :param claude_session_id: Claude Code session id the CLI reported.
    :param cwd: Resolved working directory the CLI ran in.
    """
    write_resume_record(
        session_key,
        ClaudeResumeRecord(
            claude_session_id=claude_session_id,
            cwd=str(cwd),
            message_count=len(history),
            fingerprint=history_fingerprint(history),
        ),
    )


def clear_resume_record(session_key: str) -> None:
    """
    Forget the record for *session_key*; a turn in flight makes it stale.

    :param session_key: Omnigent session id, e.g. ``"conv_abc123"``.
    """
    _record_path(session_key).unlink(missing_ok=True)


def extends_recorded_history(messages: list[Message], record: ClaudeResumeRecord) -> bool:
    """
    Whether *messages* is the recorded history plus one reply and new user input.

    :param messages: This turn's history as inner :class:`Message` dicts.
    :param record: The record from the last completed turn.
    :returns: ``True`` when the recorded prefix is unchanged, only reply items
        follow it, and the history ends in new user input.
    """
    count = record.message_count
    if count <= 0 or count >= len(messages):
        return False
    if history_fingerprint(messages[:count]) != record.fingerprint:
        return False
    tail = messages[count:]
    input_start = len(tail)
    while input_start > 0 and tail[input_start - 1].get("role") == "user":
        input_start -= 1
    if input_start == len(tail):
        return False
    return all(message.get("role") in _REPLY_ROLES for message in tail[:input_start])


def resumable_claude_session(session_key: str, messages: list[Message], cwd: Path) -> str | None:
    """
    Return the Claude Code session id a new client can resume, if any.

    :param session_key: Omnigent session id, e.g. ``"conv_abc123"``.
    :param messages: This turn's history as inner :class:`Message` dicts.
    :param cwd: Resolved working directory the new CLI runs in.
    :returns: The Claude Code session id, or ``None`` to replay history.
    """
    from omnigent.harnesses.claude_native.main import (
        _CLAUDE_SESSION_ID_RE,
        _claude_project_dir_for_cwd,
        _is_resumable_claude_transcript,
    )

    record = read_resume_record(session_key)
    if record is None or record.cwd != str(cwd):
        return None
    if not _CLAUDE_SESSION_ID_RE.fullmatch(record.claude_session_id):
        return None
    if not extends_recorded_history(messages, record):
        logger.info("claude-sdk history diverged from Claude session; replaying history")
        return None
    transcript = _claude_project_dir_for_cwd(cwd) / f"{record.claude_session_id}.jsonl"
    if not _is_resumable_claude_transcript(transcript):
        return None
    return record.claude_session_id
