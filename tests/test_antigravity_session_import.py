"""Tests for importing local Antigravity (agy) CLI sessions."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Sequence
from pathlib import Path

import pytest
from click.testing import CliRunner

from omnigent.cli import import_session_command
from omnigent.entities import MessageData
from omnigent.session_import import local as local_import
from omnigent.session_import.antigravity import (
    _workspace_from_uri,
    list_recent_antigravity_sessions,
    load_antigravity_session,
)
from omnigent.session_import.models import MAX_RESPONSE_ID_LENGTH, SessionImportNotFoundError


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _pb_varint(field_number: int, value: int) -> bytes:
    return _encode_varint((field_number << 3) | 0) + _encode_varint(value)


def _pb_fixed32(field_number: int, raw: bytes) -> bytes:
    assert len(raw) == 4
    return _encode_varint((field_number << 3) | 5) + raw


def _pb_fixed64(field_number: int, raw: bytes) -> bytes:
    assert len(raw) == 8
    return _encode_varint((field_number << 3) | 1) + raw


def _pb_bytes(field_number: int, payload: bytes) -> bytes:
    return _encode_varint((field_number << 3) | 2) + _encode_varint(len(payload)) + payload


def _pb_str(field_number: int, text: str) -> bytes:
    return _pb_bytes(field_number, text.encode("utf-8"))


def _user_input_step_payload(
    *,
    user_response: str = "",
    item_texts: tuple[str, ...] = (),
) -> bytes:
    inner = bytearray()
    if user_response:
        inner.extend(_pb_str(2, user_response))
    for chunk in item_texts:
        inner.extend(_pb_bytes(3, _pb_str(1, chunk)))
    return _pb_varint(1, 14) + _pb_varint(4, 3) + _pb_bytes(19, bytes(inner))


def _planner_response_step_payload(
    *,
    response: str = "",
    modified_response: str = "",
    thinking: str = "",
) -> bytes:
    inner = bytearray()
    if response:
        inner.extend(_pb_str(1, response))
    if thinking:
        inner.extend(_pb_str(3, thinking))
    if modified_response:
        inner.extend(_pb_str(8, modified_response))
    return _pb_varint(1, 15) + _pb_varint(4, 3) + _pb_bytes(20, bytes(inner))


def _trajectory_metadata_blob(*, folder_uri: str = "", git_root_uri: str = "") -> bytes:
    ws = bytearray()
    if folder_uri:
        ws.extend(_pb_str(1, folder_uri))
    if git_root_uri:
        ws.extend(_pb_str(2, git_root_uri))
    return _pb_bytes(1, bytes(ws))


def _create_conversation_db(
    home: Path,
    conversation_id: str,
    *,
    steps: Sequence[tuple[int, int, object]] = (),
    metadata_blob: bytes | None = None,
    has_parent_ref: bool = False,
    wal_mode: bool = False,
) -> Path:
    convs = home / "conversations"
    convs.mkdir(parents=True, exist_ok=True)
    db_path = convs / f"{conversation_id}.db"
    conn = sqlite3.connect(db_path)
    try:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE steps (
                idx INTEGER PRIMARY KEY,
                step_type INTEGER NOT NULL DEFAULT 0,
                status INTEGER NOT NULL DEFAULT 3,
                step_payload BLOB,
                step_format INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE trajectory_metadata_blob (
                id TEXT PRIMARY KEY,
                data BLOB
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE parent_references (
                idx INTEGER PRIMARY KEY,
                data BLOB
            )
            """
        )
        for idx, step_type, payload in steps:
            conn.execute(
                "INSERT INTO steps (idx, step_type, step_payload) VALUES (?, ?, ?)",
                (idx, step_type, payload),
            )
        if metadata_blob is not None:
            conn.execute(
                "INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)",
                (metadata_blob,),
            )
        if has_parent_ref:
            conn.execute("INSERT INTO parent_references (idx, data) VALUES (0, ?)", (b"parent",))
        conn.commit()
    finally:
        conn.close()
    return db_path


def _create_summaries_db(
    home: Path,
    rows: list[dict[str, object]],
    *,
    wal_mode: bool = False,
) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "conversation_summaries.db"
    conn = sqlite3.connect(db_path)
    try:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                step_count INTEGER NOT NULL DEFAULT 0,
                last_modified_time TEXT NOT NULL DEFAULT '',
                workspace_uris TEXT NOT NULL DEFAULT '[]',
                parent_conversation_id TEXT NOT NULL DEFAULT '',
                nesting_depth INTEGER NOT NULL DEFAULT 0,
                last_user_input_time TEXT NOT NULL DEFAULT ''
            )
            """
        )
        for row in rows:
            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id,
                    title,
                    step_count,
                    last_modified_time,
                    workspace_uris,
                    parent_conversation_id,
                    nesting_depth,
                    last_user_input_time
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["conversation_id"],
                    row.get("title", ""),
                    row.get("step_count", 0),
                    row.get("last_modified_time", ""),
                    row.get("workspace_uris", "[]"),
                    row.get("parent_conversation_id", ""),
                    row.get("nesting_depth", 0),
                    row.get("last_user_input_time", ""),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_list_recent_antigravity_sessions_filters_subagents_empty_and_orders_newest_first(
    tmp_path: Path,
) -> None:
    _create_conversation_db(
        tmp_path,
        "conv-older",
        steps=[(0, 14, _user_input_step_payload(user_response="older"))],
    )
    _create_conversation_db(
        tmp_path,
        "conv-newer",
        steps=[(0, 14, _user_input_step_payload(user_response="newer"))],
    )
    _create_conversation_db(tmp_path, "conv-empty", steps=[])
    _create_conversation_db(
        tmp_path,
        "conv-system-only",
        steps=[(0, 98, b"\x08\x62")],
    )
    _create_conversation_db(
        tmp_path,
        "conv-stale-zero-summary",
        steps=[(0, 14, _user_input_step_payload(user_response="real turn"))],
    )
    _create_conversation_db(
        tmp_path,
        "conv-subagent-parent",
        steps=[(0, 14, _user_input_step_payload(user_response="child"))],
    )
    _create_conversation_db(
        tmp_path,
        "conv-subagent-depth",
        steps=[(0, 14, _user_input_step_payload(user_response="nested"))],
    )
    unindexed = _create_conversation_db(
        tmp_path,
        "conv-unindexed",
        steps=[(0, 14, _user_input_step_payload(user_response="unindexed"))],
    )
    _create_conversation_db(
        tmp_path,
        "conv-unindexed-child",
        steps=[(0, 14, _user_input_step_payload(user_response="hidden child"))],
        has_parent_ref=True,
    )
    _create_conversation_db(
        tmp_path,
        "conv-unindexed-empty",
        steps=[(0, 98, b"")],
    )
    os.utime(unindexed, (1_700_000_050, 1_700_000_050))

    _create_summaries_db(
        tmp_path,
        [
            {
                "conversation_id": "conv-older",
                "title": "Older",
                "step_count": 2,
                "last_modified_time": "2023-11-14 22:13:20.123456789+00:00",
                "last_user_input_time": "2023-11-14 22:13:20.123456789+00:00",
            },
            {
                "conversation_id": "conv-newer",
                "title": "Newer",
                "step_count": 4,
                "last_modified_time": "2023-11-14 22:15:00.987654321+00:00",
                "last_user_input_time": "2023-11-14 22:15:00.987654321+00:00",
            },
            {
                "conversation_id": "conv-empty",
                "step_count": 0,
                "last_modified_time": "0001-01-01 00:00:00+00:00",
            },
            {
                # Summary says non-empty, but DB only contains non-chat checkpoint steps.
                "conversation_id": "conv-system-only",
                "step_count": 3,
                "last_modified_time": "2023-11-14 22:17:00+00:00",
            },
            {
                # Summary is stale (step_count=0), but DB actually has visible turns.
                "conversation_id": "conv-stale-zero-summary",
                "step_count": 0,
                "last_modified_time": "2023-11-14 22:14:30+00:00",
            },
            {
                "conversation_id": "conv-subagent-parent",
                "step_count": 2,
                "parent_conversation_id": "conv-newer",
                "last_modified_time": "2023-11-14 22:16:00+00:00",
            },
            {
                "conversation_id": "conv-subagent-depth",
                "step_count": 2,
                "nesting_depth": 1,
                "last_modified_time": "2023-11-14 22:16:00+00:00",
            },
        ],
    )

    listed = list_recent_antigravity_sessions(limit=10, antigravity_home=tmp_path)
    assert [sid for sid, _ in listed] == [
        "conv-newer",
        "conv-stale-zero-summary",
        "conv-unindexed",
        "conv-older",
    ]

    limited = list_recent_antigravity_sessions(limit=2, antigravity_home=tmp_path)
    assert [sid for sid, _ in limited] == ["conv-newer", "conv-stale-zero-summary"]
    assert list_recent_antigravity_sessions(limit=0, antigravity_home=tmp_path) == []
    assert list_recent_antigravity_sessions(limit=-1, antigravity_home=tmp_path) == []


def test_list_recent_antigravity_sessions_handles_minimal_summary_schema(tmp_path: Path) -> None:
    _create_conversation_db(
        tmp_path,
        "conv-top",
        steps=[(0, 14, _user_input_step_payload(user_response="top level"))],
    )
    _create_conversation_db(
        tmp_path,
        "conv-child",
        steps=[(0, 14, _user_input_step_payload(user_response="subagent"))],
        has_parent_ref=True,
    )
    # Summary DB omits step_count, parent_conversation_id, and nesting_depth.
    summary_db = tmp_path / "conversation_summaries.db"
    conn = sqlite3.connect(summary_db)
    try:
        conn.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time TEXT)"
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES ('conv-top', 'Top', '2026-08-17T10:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES "
            "('conv-child', 'Child', '2026-08-17T11:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()

    listed = list_recent_antigravity_sessions(limit=10, antigravity_home=tmp_path)
    assert [sid for sid, _ in listed] == ["conv-top"]


def test_load_antigravity_session_decodes_protobuf_steps_title_and_workspace(
    tmp_path: Path,
) -> None:
    conv_id = "470a4bbe-a998-4103-952c-8ee2ce76ddf0"
    _create_conversation_db(
        tmp_path,
        conv_id,
        steps=[
            (0, 14, _user_input_step_payload(user_response="Fix the OAuth refresh bug")),
            (1, 98, b"\x08\x62"),  # non-chat checkpoint step
            (
                2,
                15,
                _planner_response_step_payload(
                    response="raw draft",
                    modified_response="I will inspect oauth_client.py first.",
                    thinking="checking token expiry logic",
                ),
            ),
            (3, 23, b"\x08\x17"),  # non-chat tool/task step
            (4, 14, _user_input_step_payload(item_texts=("Run ", "the unit tests"))),
            (5, 15, _planner_response_step_payload(response="All 12 tests pass.")),
            (6, 15, _planner_response_step_payload(response="   ")),  # whitespace-only skipped
            (7, 14, b"\xff\xff\xff"),  # corrupt step skipped without failing session
            (8, 14, 123456),  # non-bytes SQLite value skipped safely without OOM/TypeError
        ],
    )
    _create_summaries_db(
        tmp_path,
        [
            {
                "conversation_id": conv_id,
                "title": "Fix OAuth token refresh",
                "step_count": 9,
                "workspace_uris": json.dumps(
                    ["https://example.com/ignored", "file:///tmp/my%20repo"]
                ),
                "last_modified_time": "2026-08-17 15:08:19.535969202+00:00",
            }
        ],
    )

    loaded = load_antigravity_session(conv_id, antigravity_home=tmp_path)
    assert loaded.source == "antigravity"
    assert loaded.external_session_id == conv_id
    assert loaded.workspace == "/tmp/my repo"
    assert loaded.native_title == "Fix OAuth token refresh"
    assert loaded.title == "Fix OAuth token refresh"
    assert len(loaded.items) == 4

    assert [item.response_id for item in loaded.items] == [
        f"agy_{conv_id}_0",
        f"agy_{conv_id}_2",
        f"agy_{conv_id}_4",
        f"agy_{conv_id}_5",
    ]
    roles_and_texts = []
    for item in loaded.items:
        assert isinstance(item.data, MessageData)
        block = item.data.content[0]
        assert isinstance(block, dict)
        roles_and_texts.append((item.data.role, item.data.agent, block["type"], block["text"]))
    assert roles_and_texts == [
        ("user", None, "input_text", "Fix the OAuth refresh bug"),
        (
            "assistant",
            "antigravity-native-ui",
            "output_text",
            "I will inspect oauth_client.py first.",
        ),
        ("user", None, "input_text", "Run the unit tests"),
        ("assistant", "antigravity-native-ui", "output_text", "All 12 tests pass."),
    ]


def test_load_antigravity_session_protobuf_edge_cases_and_long_response_ids(
    tmp_path: Path,
) -> None:
    # 90-char session id exercises bounded_response_id hashing (<= 64 chars).
    long_id = "conv-" + ("a1b2c3d4e5" * 8)

    # Protobuf starting with b"\x0a{" (field 1 length 123) must NOT be misrouted as JSON.
    starts_with_lf_brace = _pb_bytes(1, b"x" * 123) + _pb_bytes(19, _pb_str(2, "Survived 0x0a{"))
    assert starts_with_lf_brace.startswith(b"\x0a{")

    # Multiple field 20 occurrences merge per protobuf semantics + preceded by fixed32/fixed64.
    merged_planner = (
        _pb_fixed32(2, b"\x01\x02\x03\x04")
        + _pb_fixed64(3, b"\x01\x02\x03\x04\x05\x06\x07\x08")
        + _pb_bytes(20, _pb_str(1, "base response"))
        + _pb_bytes(20, _pb_str(8, "merged modified response"))
    )

    # Invalid UTF-8 in userResponse falls back to items[].
    invalid_utf8_fallback = _pb_bytes(
        19,
        _pb_bytes(2, b"\xff\xfe") + _pb_bytes(3, _pb_str(1, "UTF-8 fallback text")),
    )

    _create_conversation_db(
        tmp_path,
        long_id,
        steps=[
            (0, 14, starts_with_lf_brace),
            (1, 15, merged_planner),
            (2, 14, invalid_utf8_fallback),
        ],
    )
    _create_summaries_db(
        tmp_path,
        [
            {
                "conversation_id": long_id,
                "title": "T" * 700,
                "step_count": 3,
                "last_modified_time": "2026-08-17T10:00:00Z",
            }
        ],
    )

    loaded = load_antigravity_session(long_id, antigravity_home=tmp_path)
    assert loaded.native_title == "T" * 512
    assert len(loaded.items) == 3
    response_ids = [item.response_id for item in loaded.items]
    assert len(set(response_ids)) == 3
    assert all(len(rid) <= MAX_RESPONSE_ID_LENGTH for rid in response_ids)

    texts = []
    for item in loaded.items:
        assert isinstance(item.data, MessageData)
        block = item.data.content[0]
        assert isinstance(block, dict)
        texts.append(block["text"])
    assert texts == [
        "Survived 0x0a{",
        "merged modified response",
        "UTF-8 fallback text",
    ]


def test_load_antigravity_session_falls_back_to_trajectory_metadata_and_json_steps(
    tmp_path: Path,
) -> None:
    conv_id = "json-fallback-1"
    user_json = json.dumps({"userInput": {"userResponse": "Hello from JSON"}}).encode("utf-8")
    asst_json = json.dumps({"plannerResponse": {"modifiedResponse": "Hi back!"}}).encode("utf-8")
    _create_conversation_db(
        tmp_path,
        conv_id,
        steps=[(0, 14, user_json), (1, 15, asst_json)],
        metadata_blob=_trajectory_metadata_blob(git_root_uri="file:///workspace/demo-project"),
    )

    loaded = load_antigravity_session(conv_id, antigravity_home=tmp_path)
    assert loaded.workspace == "/workspace/demo-project"
    assert loaded.native_title is None
    assert loaded.title == "Hello from JSON"
    assert len(loaded.items) == 2


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("file:///tmp/foo%2520bar", "/tmp/foo%20bar"),
        ("file:///tmp/my%20repo", "/tmp/my repo"),
        ("file:///C:/Users/alice/repo", "C:/Users/alice/repo"),
        ("file:///C%3A/Users/alice/repo", "C:/Users/alice/repo"),
        ("file://LOCALHOST/tmp/repo", "/tmp/repo"),
        ("file://remote-host/share/repo", None),
        ("https://example.com/repo", None),
        ("file:///", "/"),
        ("file:///tmp/trailing%20", "/tmp/trailing "),
        ("file://", None),
    ],
)
def test_workspace_from_uri_decodes_safely_without_double_unquoting(
    uri: str, expected: str | None
) -> None:
    assert _workspace_from_uri(uri) == expected


def test_load_antigravity_session_reads_live_wal_and_readonly_fallback(
    tmp_path: Path,
) -> None:
    conv_id = "wal-live-session"
    db_path = _create_conversation_db(
        tmp_path,
        conv_id,
        steps=[(0, 14, _user_input_step_payload(user_response="First turn"))],
        wal_mode=True,
    )
    # Keep a live writer open with an uncheckpointed WAL transaction.
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO steps (idx, step_type, step_payload) VALUES (?, ?, ?)",
            (1, 15, _planner_response_step_payload(response="Live WAL reply")),
        )
        writer.commit()
        wal_path = Path(f"{db_path}-wal")
        assert wal_path.is_file()
        wal_size_before = wal_path.stat().st_size

        loaded = load_antigravity_session(conv_id, antigravity_home=tmp_path)
        assert len(loaded.items) == 2
        assert wal_path.is_file()
        assert wal_path.stat().st_size == wal_size_before
    finally:
        writer.close()

    # Exercise the snapshot fallback: remove -shm and make DB file + dir read-only (0o444/0o555).
    shm_path = Path(f"{db_path}-shm")
    if shm_path.exists():
        shm_path.unlink()
    convs_dir = tmp_path / "conversations"
    os.chmod(db_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    os.chmod(convs_dir, stat.S_IRUSR | stat.S_IXUSR)
    try:
        loaded_ro = load_antigravity_session(conv_id, antigravity_home=tmp_path)
        assert len(loaded_ro.items) == 2
    finally:
        os.chmod(convs_dir, stat.S_IRWXU)
        os.chmod(db_path, stat.S_IRUSR | stat.S_IWUSR)


def test_antigravity_import_rejects_symlinks_escaping_conversations_dir(tmp_path: Path) -> None:
    outside_home = tmp_path / "outside"
    outside_db = _create_conversation_db(
        outside_home,
        "secret",
        steps=[(0, 14, _user_input_step_payload(user_response="secret data"))],
    )
    agy_home = tmp_path / "agy"
    convs = agy_home / "conversations"
    convs.mkdir(parents=True, exist_ok=True)
    (convs / "escaped.db").symlink_to(outside_db)

    assert list_recent_antigravity_sessions(limit=10, antigravity_home=agy_home) == []
    with pytest.raises(SessionImportNotFoundError):
        load_antigravity_session("escaped", antigravity_home=agy_home)


@pytest.mark.parametrize(
    "bad_id",
    ["", "../escape", "nested/id", "a..b", "missing-conversation"],
)
def test_load_antigravity_session_rejects_missing_or_unsafe_ids(
    tmp_path: Path, bad_id: str
) -> None:
    with pytest.raises(SessionImportNotFoundError):
        load_antigravity_session(bad_id, antigravity_home=tmp_path)


def test_load_antigravity_session_raises_when_no_visible_messages(tmp_path: Path) -> None:
    _create_conversation_db(tmp_path, "empty-steps", steps=[(0, 98, b"\x08\x62")])
    with pytest.raises(SessionImportNotFoundError, match="no importable history"):
        load_antigravity_session("empty-steps", antigravity_home=tmp_path)


def test_local_import_dispatcher_cross_harness_recency_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    agy_home = tmp_path / ".gemini" / "antigravity-cli"
    _create_conversation_db(
        agy_home,
        "agy-session-1",
        steps=[
            (0, 14, _user_input_step_payload(user_response="Dispatch test")),
            (1, 15, _planner_response_step_payload(response="Ready")),
        ],
    )
    _create_summaries_db(
        agy_home,
        [
            {
                "conversation_id": "agy-session-1",
                "title": "Antigravity Session",
                "step_count": 2,
                "last_modified_time": "2026-08-17 15:08:19.000000000+00:00",
            }
        ],
    )
    # Place an older Claude transcript alongside it to verify global recency merge.
    claude_dir = tmp_path / ".claude" / "projects" / "demo"
    claude_dir.mkdir(parents=True, exist_ok=True)
    claude_file = claude_dir / "claude-older.jsonl"
    claude_file.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    os.utime(claude_file, (1_700_000_000, 1_700_000_000))

    assert local_import.list_recent_local_session_ids("antigravity", limit=5) == ("agy-session-1",)
    merged = local_import.list_recent_sessions_across_harnesses(limit=5)
    assert merged[:2] == [("antigravity", "agy-session-1"), ("claude", "claude-older")]

    loaded = local_import.load_local_session("antigravity", "agy-session-1")
    assert loaded.source == "antigravity"
    assert len(loaded.items) == 2

    runner = CliRunner()
    result = runner.invoke(import_session_command, ["--harness", "antigravity"])
    # Fails on missing --session/--last rather than rejecting --harness antigravity.
    assert result.exit_code != 0
    assert "Invalid value for '--harness'" not in result.output
