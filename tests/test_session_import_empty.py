"""Empty sessions raise SessionImportEmptyError; unreadable ones never do.

A session with no history is skipped, not failed. Codex writes a rollout as soon as
it opens, so a session closed without a prompt leaves one with only
``session_meta`` (or only the injected AGENTS.md / environment context). A loader
reports such a session as empty only when it read every record and each one is of a
kind that holds no importable history. A corrupt, unfamiliar or unreadable transcript
keeps its read failure, so it is never reported as "nothing to import".
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnigent.session_import.errors import (
    SKIPPED_IMPORT_CODES,
    ImportErrorCode,
    import_code_is_retryable,
    reports_empty_session,
)
from omnigent.session_import.local import (
    TranscriptRead,
    list_recent_local_session_ids,
    load_local_session,
    raise_without_history,
)
from omnigent.session_import.models import (
    SessionImportEmptyError,
    SessionImportNotFoundError,
)


def _rec(kind: str, payload: dict) -> str:
    return json.dumps({"timestamp": "2026-10-03T00:00:00.000Z", "type": kind, "payload": payload})


def _msg(role: str, text: str) -> str:
    block = "input_text" if role in ("user", "developer") else "output_text"
    return _rec(
        "response_item",
        {
            "type": "message",
            "role": role,
            "content": [{"type": block, "text": text}],
        },
    )


def _meta(session_id: str, source: object = "cli") -> str:
    return _rec(
        "session_meta",
        {"id": session_id, "cwd": "/repo", "originator": "codex_cli_rs", "source": source},
    )


def rollout_path(home: Path, session_id: str) -> Path:
    return (
        home
        / ".codex"
        / "sessions"
        / "2026"
        / "10"
        / "03"
        / f"rollout-2026-10-03T00-00-00-{session_id}.jsonl"
    )


def write_rollout(home: Path, session_id: str, lines: list[str], *, mtime: float) -> Path:
    path = rollout_path(home, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def normal_lines(session_id: str) -> list[str]:
    return [
        _meta(session_id),
        _rec("turn_context", {"turn_id": "t0", "cwd": "/repo"}),
        _msg("user", "summarize the repo"),
        _msg("assistant", "here it is"),
    ]


def meta_only_lines(session_id: str) -> list[str]:
    """What Codex leaves when it is opened and closed without a prompt."""
    return [_meta(session_id)]


def context_only_lines(session_id: str) -> list[str]:
    """Injected context, then the first turn aborted before any message."""
    return [
        _meta(session_id),
        _msg("developer", "<permissions instructions>sandboxed</permissions instructions>"),
        _msg(
            "user",
            "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>be brief</INSTRUCTIONS>",
        ),
        _msg("user", "<environment_context>\n  <cwd>/repo</cwd>\n</environment_context>"),
        _rec("turn_context", {"turn_id": "t0", "cwd": "/repo"}),
        _rec("event_msg", {"type": "turn_aborted", "reason": "interrupted"}),
    ]


# Session IDs used for tests
_NORMAL = "0199a5c0-0000-7abc-8def-000000000001"
_EMPTY = "0199a5c0-0000-7abc-8def-000000000002"
_CONTEXT_ONLY = "0199a5c0-0000-7abc-8def-000000000003"
_SUBAGENT = "0199a5c0-0000-7abc-8def-000000000004"
_EXEC = "0199a5c0-0000-7abc-8def-000000000005"
_CLAUDE_EMPTY = "a1b2c3d4-1234-5678-9abc-def012345670"


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """A HOME for real Claude/Codex transcripts."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    return tmp_path


def test_session_empty_is_a_non_retryable_skip() -> None:
    assert ImportErrorCode.SESSION_EMPTY == "session_empty"
    assert import_code_is_retryable(ImportErrorCode.SESSION_EMPTY) is False
    assert frozenset({"session_empty"}) == SKIPPED_IMPORT_CODES


def test_empty_error_is_still_a_not_found_error_for_older_callers() -> None:
    assert issubclass(SessionImportEmptyError, SessionImportNotFoundError)


def test_reports_empty_session_matches_the_loader_wording_only() -> None:
    assert reports_empty_session("Codex session '0199' has no importable history")
    assert reports_empty_session("Claude Code session 'x' has no importable history.")
    assert not reports_empty_session("Codex session '0199' was not found")
    assert not reports_empty_session("This session's transcript could not be read.")
    assert not reports_empty_session(None)


def test_codex_rollout_with_only_session_meta_is_empty(home: Path) -> None:
    write_rollout(home, _EMPTY, meta_only_lines(_EMPTY), mtime=1_000)
    with pytest.raises(SessionImportEmptyError) as exc_info:
        load_local_session("codex", _EMPTY)
    # Still a not-found error for callers that predate the subclass.
    assert isinstance(exc_info.value, SessionImportNotFoundError)
    assert str(exc_info.value) == f"Codex session {_EMPTY!r} has no importable history"


def test_codex_rollout_with_only_injected_context_is_empty(home: Path) -> None:
    # It used to import as a blank "Untitled session" of hidden items.
    write_rollout(home, _CONTEXT_ONLY, context_only_lines(_CONTEXT_ONLY), mtime=1_000)
    with pytest.raises(SessionImportEmptyError):
        load_local_session("codex", _CONTEXT_ONLY)


def test_codex_session_with_a_prompt_still_imports(home: Path) -> None:
    write_rollout(
        home, _NORMAL, [*context_only_lines(_NORMAL), _msg("user", "real prompt")], mtime=1
    )
    session = load_local_session("codex", _NORMAL)
    assert session.title == "real prompt"


def test_claude_transcript_without_messages_is_empty(home: Path) -> None:
    project = home / ".claude" / "projects" / "-repo"
    project.mkdir(parents=True)
    (project / f"{_CLAUDE_EMPTY}.jsonl").write_text(
        json.dumps({"type": "summary", "summary": "nothing", "leafUuid": "u1"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SessionImportEmptyError):
        load_local_session("claude", _CLAUDE_EMPTY)


def test_missing_session_is_not_empty(home: Path) -> None:
    with pytest.raises(SessionImportNotFoundError) as exc_info:
        load_local_session("codex", _EMPTY)
    assert not isinstance(exc_info.value, SessionImportEmptyError)


def test_listing_skips_subagent_and_exec_rollouts(home: Path) -> None:
    write_rollout(home, _EMPTY, meta_only_lines(_EMPTY), mtime=1_000)
    write_rollout(home, _NORMAL, normal_lines(_NORMAL), mtime=2_000)
    write_rollout(home, _CONTEXT_ONLY, context_only_lines(_CONTEXT_ONLY), mtime=3_000)
    subagent = {"subagent": {"thread_spawn": {"parent_thread_id": _NORMAL, "depth": 1}}}
    write_rollout(
        home, _SUBAGENT, [_meta(_SUBAGENT, subagent), _msg("user", "child task")], mtime=4_000
    )
    write_rollout(home, _EXEC, [_meta(_EXEC, "exec"), _msg("user", "automation")], mtime=5_000)
    assert list_recent_local_session_ids("codex", limit=10) == (_CONTEXT_ONLY, _NORMAL, _EMPTY)


# --- One verdict per loader: empty, unreadable, or unsupported ---------------------
#
# Each row writes one transcript and states the exact exception the loader must raise.
# ``type(...) is`` is checked, not ``isinstance``: a JSON error is also a ValueError,
# and a plain ValueError would hide the difference.


def _jsonl(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _claude(home: Path, sid: str, lines: list[str]) -> None:
    _jsonl(home / ".claude" / "projects" / "-repo" / f"{sid}.jsonl", lines)


def _qwen(home: Path, sid: str, lines: list[str]) -> None:
    _jsonl(home / ".qwen" / "projects" / "-w" / "chats" / f"{sid}.jsonl", lines)


def _kiro(home: Path, sid: str, lines: list[str]) -> None:
    root = home / ".kiro" / "sessions" / "cli"
    (root / f"{sid}.json").parent.mkdir(parents=True, exist_ok=True)
    (root / f"{sid}.json").write_text(json.dumps({"cwd": "/w"}), encoding="utf-8")
    _jsonl(root / f"{sid}.jsonl", lines)


def _kimi(home: Path, sid: str, lines: list[str]) -> None:
    _jsonl(home / ".kimi-code" / "sessions" / "ws" / sid / "agents" / "main" / "wire.jsonl", lines)


def _pi(home: Path, sid: str, lines: list[str]) -> None:
    _jsonl(home / ".pi" / "agent" / "sessions" / "p" / f"stamp_{sid}.jsonl", lines)


def _codex(home: Path, sid: str, lines: list[str]) -> None:
    write_rollout(home, sid, lines, mtime=1_000)


_CORRUPT = "not-json"
_KIRO_SID = "k-table"
_KIMI_SID = "session_table"
_PI_SID = "019f8648-2797-7170-bf73-837f2655c47e"
_QWEN_SID = "019f8648-2797-7170-bf73-837f2655c47f"
_CLAUDE_SID = "a1b2c3d4-1234-5678-9abc-def012345671"

_PI_HEADER = json.dumps({"type": "session", "version": 3, "id": _PI_SID, "cwd": "/repo"})
_QWEN_USER = json.dumps({"uuid": "u1", "type": "user", "message": {"parts": [{"text": "hi"}]}})

# The first three rows of a sanitized real Kimi session: setup only, no prompt.
_KIMI_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "kimi_wire" / "completed.jsonl"
_KIMI_SETUP_PREFIX = _KIMI_FIXTURE.read_text(encoding="utf-8").splitlines()[:3]

_CLAUDE_META_RECORDS = [
    json.dumps({"type": "file-history-snapshot", "messageId": "m0", "snapshot": {}}),
    json.dumps({"type": "system", "subtype": "turn_duration", "durationMs": 1}),
]

# (loader source, writer, transcript lines, session id, exact exception)
_VERDICTS = [
    pytest.param(
        "claude",
        _claude,
        [_CORRUPT] * 3,
        _CLAUDE_SID,
        json.JSONDecodeError,
        id="claude-all-corrupt",
    ),
    pytest.param(
        "claude",
        _claude,
        [*_CLAUDE_META_RECORDS, _CORRUPT],
        _CLAUDE_SID,
        json.JSONDecodeError,
        id="claude-header-then-corrupt-prompt",
    ),
    pytest.param(
        "claude",
        _claude,
        [*_CLAUDE_META_RECORDS, json.dumps({"type": "mystery", "x": 1})],
        _CLAUDE_SID,
        SessionImportEmptyError,
        id="claude-unrecognised-kind-only-is-empty",
    ),
    pytest.param(
        "qwen", _qwen, [_CORRUPT] * 3, _QWEN_SID, json.JSONDecodeError, id="qwen-all-corrupt"
    ),
    pytest.param(
        "qwen",
        _qwen,
        [json.dumps({"uuid": "s0", "type": "system"}), _CORRUPT],
        _QWEN_SID,
        json.JSONDecodeError,
        id="qwen-header-then-corrupt-prompt",
    ),
    pytest.param(
        "qwen",
        _qwen,
        [json.dumps({"uuid": "x1", "type": "mystery"})],
        _QWEN_SID,
        SessionImportEmptyError,
        id="qwen-unrecognised-kind-only-is-empty",
    ),
    pytest.param(
        "kiro", _kiro, [_CORRUPT] * 3, _KIRO_SID, json.JSONDecodeError, id="kiro-all-corrupt"
    ),
    pytest.param(
        "kiro",
        _kiro,
        [json.dumps({"kind": "ToolResults", "data": {}}), _CORRUPT],
        _KIRO_SID,
        json.JSONDecodeError,
        id="kiro-header-then-corrupt-prompt",
    ),
    pytest.param(
        "kiro",
        _kiro,
        [json.dumps({"kind": "Mystery", "data": {}})],
        _KIRO_SID,
        SessionImportEmptyError,
        id="kiro-unrecognised-kind-only-is-empty",
    ),
    pytest.param(
        "kimi", _kimi, [_CORRUPT] * 3, _KIMI_SID, json.JSONDecodeError, id="kimi-all-corrupt"
    ),
    pytest.param(
        "kimi",
        _kimi,
        [json.dumps({"type": "usage.record"}), _CORRUPT],
        _KIMI_SID,
        json.JSONDecodeError,
        id="kimi-header-then-corrupt-prompt",
    ),
    pytest.param(
        "kimi",
        _kimi,
        [json.dumps({"type": "mystery"})],
        _KIMI_SID,
        SessionImportEmptyError,
        id="kimi-unrecognised-kind-only-is-empty",
    ),
    pytest.param(
        "pi",
        _pi,
        [_PI_HEADER, _CORRUPT],
        _PI_SID,
        json.JSONDecodeError,
        id="pi-header-then-corrupt-prompt",
    ),
    pytest.param(
        "pi",
        _pi,
        [_PI_HEADER, json.dumps({"type": "mystery", "id": "x"})],
        _PI_SID,
        SessionImportEmptyError,
        id="pi-unrecognised-kind-only-is-empty",
    ),
    pytest.param(
        "codex",
        _codex,
        [_meta(_NORMAL), _CORRUPT],
        _NORMAL,
        json.JSONDecodeError,
        id="codex-header-then-corrupt-prompt",
    ),
    pytest.param(
        "codex",
        _codex,
        [_meta(_NORMAL), _rec("mystery", {"x": 1})],
        _NORMAL,
        SessionImportEmptyError,
        id="codex-unrecognised-kind-only-is-empty",
    ),
    pytest.param(
        "codex",
        _codex,
        [_meta(_NORMAL), *context_only_lines(_NORMAL)[1:]],
        _NORMAL,
        SessionImportEmptyError,
        id="codex-injected-context-only-is-empty",
    ),
    pytest.param(
        "codex",
        _codex,
        [
            _rec(
                "session_meta",
                {
                    "id": _NORMAL,
                    "cwd": "/repo",
                    "history_base": {
                        "thread_id": "0199a5c0-0000-7abc-8def-0000000000aa",
                        "end_ordinal_exclusive": 2,
                    },
                },
            )
        ],
        _NORMAL,
        FileNotFoundError,
        id="codex-fork-with-missing-base",
    ),
    pytest.param(
        "codex",
        _codex,
        [
            _meta(_NORMAL),
            _rec("event_msg", {"type": "turn_aborted", "reason": "interrupted"}),
            _rec("response_item", {"type": "web_search_call", "status": "completed"}),
        ],
        _NORMAL,
        SessionImportEmptyError,
        id="codex-event-and-web-search-only-is-empty",
    ),
    pytest.param(
        "claude",
        _claude,
        [*_CLAUDE_META_RECORDS, json.dumps({"type": 5})],
        _CLAUDE_SID,
        json.JSONDecodeError,
        id="claude-non-string-type-is-malformed",
    ),
    pytest.param(
        "codex",
        _codex,
        [
            _meta(_NORMAL),
            json.dumps({"timestamp": "2026-10-03T00:00:00.000Z", "type": 5, "payload": {"x": 1}}),
        ],
        _NORMAL,
        json.JSONDecodeError,
        id="codex-non-string-type-is-malformed",
    ),
    pytest.param(
        "codex",
        _codex,
        [
            _meta(_NORMAL),
            _rec(
                "response_item",
                {"type": "message", "role": [], "content": [{"type": "input_text", "text": "hi"}]},
            ),
        ],
        _NORMAL,
        json.JSONDecodeError,
        id="codex-message-role-not-a-string-is-malformed",
    ),
    pytest.param(
        "qwen",
        _qwen,
        [json.dumps({"uuid": "s0", "type": "system"}), json.dumps({"uuid": "u1", "type": 5})],
        _QWEN_SID,
        json.JSONDecodeError,
        id="qwen-non-string-type-is-malformed",
    ),
    pytest.param(
        "kiro",
        _kiro,
        [json.dumps({"kind": "ToolResults", "data": {}}), json.dumps({"kind": 5, "data": {}})],
        _KIRO_SID,
        json.JSONDecodeError,
        id="kiro-non-string-kind-is-malformed",
    ),
    pytest.param(
        "kimi",
        _kimi,
        [json.dumps({"type": "metadata"}), json.dumps({"type": 5})],
        _KIMI_SID,
        json.JSONDecodeError,
        id="kimi-non-string-type-is-malformed",
    ),
    pytest.param(
        "kimi",
        _kimi,
        [
            json.dumps({"type": "metadata"}),
            json.dumps(
                {
                    "type": "turn.prompt",
                    "input": [{"type": "text", "text": "hi"}],
                    "origin": {"kind": 5},
                }
            ),
        ],
        _KIMI_SID,
        json.JSONDecodeError,
        id="kimi-origin-kind-not-a-string-is-malformed",
    ),
    pytest.param(
        "pi",
        _pi,
        [
            _PI_HEADER,
            json.dumps({"type": "message", "id": "m1", "message": {"role": [], "content": "hi"}}),
        ],
        _PI_SID,
        json.JSONDecodeError,
        id="pi-message-role-not-a-string-is-malformed",
    ),
    pytest.param(
        "claude",
        _claude,
        [
            *_CLAUDE_META_RECORDS,
            json.dumps({"type": "user", "message": {"role": [], "content": "hi"}}),
        ],
        _CLAUDE_SID,
        json.JSONDecodeError,
        id="claude-user-role-not-a-string-is-malformed",
    ),
    pytest.param(
        "claude",
        _claude,
        [
            *_CLAUDE_META_RECORDS,
            json.dumps({"type": "assistant", "message": {"role": 5, "content": "hi"}}),
        ],
        _CLAUDE_SID,
        json.JSONDecodeError,
        id="claude-assistant-role-not-a-string-is-malformed",
    ),
]


@pytest.mark.parametrize(("source", "write", "lines", "session_id", "expected"), _VERDICTS)
def test_loader_verdict_is_empty_only_on_positive_evidence(
    home: Path,
    source: str,
    write,
    lines: list[str],
    session_id: str,
    expected: type[BaseException],
) -> None:
    write(home, session_id, lines)
    with pytest.raises(BaseException) as exc_info:
        load_local_session(source, session_id)  # type: ignore[arg-type]
    assert type(exc_info.value) is expected


def test_invalid_utf8_in_an_otherwise_empty_claude_transcript_is_unreadable(home: Path) -> None:
    # The parser drops a record that isn't valid UTF-8, so nothing converts; the
    # session is unreadable, not empty.
    project = home / ".claude" / "projects" / "-repo"
    project.mkdir(parents=True)
    (project / f"{_CLAUDE_EMPTY}.jsonl").write_bytes(
        json.dumps({"type": "file-history-snapshot", "messageId": "m0", "snapshot": {}}).encode()
        + b"\n"
        + b'{"type": "user", "message": {"role": "user", "content": "\xff"}}\n'
    )
    with pytest.raises(UnicodeDecodeError):
        load_local_session("claude", _CLAUDE_EMPTY)


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        pytest.param(TranscriptRead(os_error=PermissionError("denied")), PermissionError, id="os"),
        pytest.param(TranscriptRead(unresolved_ancestry=True), FileNotFoundError, id="ancestry"),
        pytest.param(TranscriptRead(undecodable=1), json.JSONDecodeError, id="undecodable"),
        pytest.param(TranscriptRead(replaced=1), UnicodeDecodeError, id="replaced"),
        pytest.param(TranscriptRead(complete=False), OSError, id="incomplete"),
        pytest.param(TranscriptRead(), SessionImportEmptyError, id="nothing-read"),
        pytest.param(
            TranscriptRead(undecodable=1, replaced=1), json.JSONDecodeError, id="undecodable-first"
        ),
        pytest.param(
            TranscriptRead(complete=False, replaced=1),
            UnicodeDecodeError,
            id="replaced-before-incomplete",
        ),
    ],
)
def test_raise_without_history_reads_the_counts_in_order(
    read: TranscriptRead, expected: type[BaseException]
) -> None:
    with pytest.raises(BaseException) as exc_info:
        raise_without_history("codex", "s1", read)
    assert type(exc_info.value) is expected


# chmod(0) only makes a file unreadable on POSIX, and root reads any file.
@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="needs a POSIX file mode that a non-root user can't read",
)
def test_kimi_wire_log_the_host_cannot_read_is_unreadable_not_empty(home: Path) -> None:
    # The forwarder swallows the read error and returns no items; the loader must report the
    # error, not an empty session.
    wire = (
        home
        / ".kimi-code"
        / "sessions"
        / "ws"
        / "session_denied"
        / "agents"
        / "main"
        / "wire.jsonl"
    )
    _kimi(home, "session_denied", [json.dumps({"type": "llm.request", "model": "m"})])
    wire.chmod(0)
    try:
        with pytest.raises(PermissionError):
            load_local_session("kimi", "session_denied")  # type: ignore[arg-type]
    finally:
        wire.chmod(0o600)


# --- A torn final record is never an empty session -----------------------------------
#
# Only the last line of a transcript can lack its newline. A live harness may still be
# writing it, so a torn line that parses is read as a record. One that doesn't parse
# means the read stopped short of the file's end, which a verdict of "empty" can't
# claim.

_TORN_SID = {
    "codex": _NORMAL,
    "claude": _CLAUDE_SID,
    "qwen": _QWEN_SID,
    "kiro": "k-torn",
    "kimi": "session_torn",
    "pi": _PI_SID,
}

_TORN_PREFIX = {
    "codex": [_meta(_NORMAL)],
    "claude": _CLAUDE_META_RECORDS,
    "qwen": [json.dumps({"uuid": "s0", "type": "system"})],
    "kiro": [json.dumps({"kind": "ToolResults", "data": {}})],
    "kimi": _KIMI_SETUP_PREFIX,
    "pi": [_PI_HEADER],
}

# An unfinished prompt, as a writer leaves it when it is cut off mid-line.
_TORN_PROMPT = (
    b'{"timestamp": "2026-10-03T00:00:01.000Z", "type": "response_item", '
    b'"payload": {"type": "message", "role": "user", '
    b'"content": [{"type": "input_text", "text": "hel'
)
_TORN_INVALID_UTF8 = (
    b'{"timestamp": "2026-10-03T00:00:01.000Z", "type": "response_item", '
    b'"payload": {"type": "message", "role": "user", '
    b'"content": [{"type": "input_text", "text": "\xff'
)


def _torn_path(source: str, home: Path, sid: str) -> Path:
    if source == "codex":
        return rollout_path(home, sid)
    if source == "claude":
        return home / ".claude" / "projects" / "-repo" / f"{sid}.jsonl"
    if source == "qwen":
        return home / ".qwen" / "projects" / "-w" / "chats" / f"{sid}.jsonl"
    if source == "kiro":
        root = home / ".kiro" / "sessions" / "cli"
        root.mkdir(parents=True, exist_ok=True)
        (root / f"{sid}.json").write_text(json.dumps({"cwd": "/w"}), encoding="utf-8")
        return root / f"{sid}.jsonl"
    if source == "kimi":
        return home / ".kimi-code" / "sessions" / "ws" / sid / "agents" / "main" / "wire.jsonl"
    if source == "pi":
        return home / ".pi" / "agent" / "sessions" / "p" / f"stamp_{sid}.jsonl"
    raise AssertionError(source)


def _write_torn(path: Path, prefix: list[str], tail: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("".join(f"{line}\n" for line in prefix).encode("utf-8") + tail)


@pytest.mark.parametrize("source", list(_TORN_SID))
@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(_TORN_PROMPT, id="malformed"),
        pytest.param(_TORN_INVALID_UTF8, id="invalid-utf8"),
    ],
)
def test_a_torn_final_record_is_never_an_empty_session(
    home: Path, source: str, tail: bytes
) -> None:
    sid = _TORN_SID[source]
    _write_torn(_torn_path(source, home, sid), _TORN_PREFIX[source], tail)
    with pytest.raises(BaseException) as exc_info:
        load_local_session(source, sid)  # type: ignore[arg-type]
    # The read stopped short of the end (READ_ERROR), not an empty or malformed verdict.
    assert type(exc_info.value) is OSError


def test_history_before_a_torn_final_record_still_imports(home: Path) -> None:
    _write_torn(
        rollout_path(home, _NORMAL),
        [_meta(_NORMAL), _msg("user", "real prompt")],
        _TORN_PROMPT,
    )
    assert load_local_session("codex", _NORMAL).title == "real prompt"


def test_a_valid_final_record_without_a_newline_is_read(home: Path) -> None:
    _write_torn(
        rollout_path(home, _NORMAL), [_meta(_NORMAL)], _msg("user", "real prompt").encode()
    )
    assert load_local_session("codex", _NORMAL).title == "real prompt"


def test_a_valid_known_final_record_without_a_newline_is_empty(home: Path) -> None:
    # The record parsed, so it is evidence: the session really is empty.
    _write_torn(
        rollout_path(home, _NORMAL),
        [_meta(_NORMAL)],
        _rec("turn_context", {"turn_id": "t0", "cwd": "/repo"}).encode(),
    )
    with pytest.raises(SessionImportEmptyError):
        load_local_session("codex", _NORMAL)


def test_a_valid_claude_record_without_a_newline_is_not_read(home: Path) -> None:
    """The Claude parser reads only newline-terminated records, so a final record without one
    is dropped. The read stopped short of it, so the session can't be called empty."""
    project = home / ".claude" / "projects" / "-repo"
    project.mkdir(parents=True, exist_ok=True)
    final = {"type": "user", "message": {"role": "user", "content": "hi"}}
    body = "".join(f"{line}\n" for line in _CLAUDE_META_RECORDS).encode("utf-8")
    (project / f"{_CLAUDE_SID}.jsonl").write_bytes(body + json.dumps(final).encode("utf-8"))
    with pytest.raises(BaseException) as exc_info:
        load_local_session("claude", _CLAUDE_SID)  # type: ignore[arg-type]
    assert type(exc_info.value) is OSError


def test_a_claude_transcript_removed_before_it_is_opened_is_a_read_error(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup finds the transcript, then it disappears before the read opens it. The
    read fails, so the session isn't reported as empty."""
    project = home / ".claude" / "projects" / "-repo"
    project.mkdir(parents=True, exist_ok=True)
    transcript = project / f"{_CLAUDE_SID}.jsonl"
    transcript.write_text("".join(f"{line}\n" for line in _CLAUDE_META_RECORDS), encoding="utf-8")
    real_open = Path.open

    def open_after_removal(self: Path, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        if self == transcript:
            self.unlink()
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_after_removal)
    with pytest.raises(BaseException) as exc_info:
        load_local_session("claude", _CLAUDE_SID)  # type: ignore[arg-type]
    assert type(exc_info.value) is FileNotFoundError
